"""Claude-powered reasoning for the research agent.

Every call returns a validated Pydantic object via structured outputs, so the
agent never parses free text. Server-side refusal fallbacks are enabled by
default (beta `server-side-fallback-2026-07-01`, `fallbacks="default"`).
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from typing import Literal, Protocol, TypeVar

import anthropic
from pydantic import BaseModel, Field

from app.services.device import Frame

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


# ---------------------------------------------------------------------------
# Structured output schemas
# ---------------------------------------------------------------------------
class SampleAnalysis(BaseModel):
    niche: str = Field(description="Concise name of the niche the sample belongs to")
    summary: str = Field(description="2-4 sentence summary of what the sample video is about")
    subtopics: list[str]
    keywords: list[str]
    target_audience: str
    content_format: str = Field(description="e.g. tutorial, commentary, review, documentary, vlog")
    what_makes_it_valuable: str
    search_queries: list[str] = Field(
        description="8-12 diverse YouTube search queries that would surface similar, relevant videos"
    )


class TriageItem(BaseModel):
    video_id: str
    relevance_score: int = Field(description="0-100 relevance to the niche and sample")
    worth_deeper_look: bool
    reason: str = Field(description="One short sentence")


class TriageResult(BaseModel):
    items: list[TriageItem]


class VideoDecision(BaseModel):
    decision: Literal["SAVE", "ANALYSE", "COMMENT_DRAFT", "SKIP"]
    relevance_score: int = Field(description="0-10 relevance to the niche")
    quality_score: int = Field(description="0-10 content quality")
    similarity_score: int = Field(description="0-10 similarity to the sample video")
    audience_interest_score: int = Field(description="0-10 potential interest to the target audience")
    novelty_score: int = Field(description="0-10 how much it adds beyond videos already researched")
    offers_something_new: bool
    deserves_further_analysis: bool
    explanation: str = Field(description="Why this decision, referring to the specific evidence")
    summary: str
    key_topics: list[str]
    discussion_points: list[str]
    insights: list[str]
    watch_notes: str = Field(description="What the playback frames showed, or 'no frames' if none were provided")
    comment_draft: str | None = Field(
        default=None,
        description="Only for COMMENT_DRAFT: a specific, genuine comment a human may choose to post. Otherwise null.",
    )
    comment_rationale: str | None = None


class ScreenCard(BaseModel):
    """A suggested-video card read from a screenshot of the YouTube app."""

    title: str = Field(description="The card's title exactly as shown (it may be cut off with an ellipsis)")
    channel: str | None = Field(default=None, description="Channel name under the title, if shown")
    duration_seconds: int | None = Field(default=None, description="Length from the thumbnail's time badge, in seconds")
    views: int | None = Field(default=None, description="View count as a number (2.3K = 2300), if shown")
    age: str | None = Field(default=None, description="Upload age as shown, e.g. '4h ago' or '2 weeks ago'")
    y_fraction: float = Field(description="Vertical position of the middle of the title text, 0 = top of the "
                                          "image, 1 = bottom")


class ScreenCards(BaseModel):
    cards: list[ScreenCard]


T = TypeVar("T", bound=BaseModel)


class ClaudeRefusal(Exception):
    pass


class ClaudeUnavailable(Exception):
    pass


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class NicheContext:
    niche: str
    keywords: list[str]
    profile: dict
    sample_title: str | None
    sample_summary: str | None


@dataclass
class VideoForReview:
    video_id: str
    title: str
    channel_title: str | None
    description: str
    tags: list[str]
    published_at: str | None
    duration_seconds: int | None
    view_count: int | None
    like_count: int | None
    comment_count: int | None
    transcript: str | None = None
    app_search_rank: int | None = None  # position in the YouTube app's search results
    top_comments: list[str] | None = None  # existing comments, most relevant first


class ResearchBrain(Protocol):
    usage: Usage
    model: str

    def analyse_sample(self, video: VideoForReview, niche: str, keywords: list[str]) -> SampleAnalysis: ...

    def triage(self, ctx: NicheContext, videos: list[VideoForReview]) -> TriageResult: ...

    def read_suggestion_cards(self, screenshot_jpeg: bytes) -> list[ScreenCard]: ...

    def evaluate(
        self,
        ctx: NicheContext,
        video: VideoForReview,
        frames: list[Frame],
        recent_research: list[str],
        allow_comment_draft: bool,
    ) -> VideoDecision: ...


SYSTEM_PROMPT = """You are the analysis core of a YouTube niche research assistant. A human creator uses you to \
study what is being published in their niche: which videos are worth studying, what topics and arguments \
recur, and where there is room for something new.

How you work:
- Judge each video on its own evidence (title, description, tags, statistics, transcript excerpt and any \
screenshots captured while the video played). Say which evidence drove a decision. If evidence is thin, \
say so and score conservatively rather than guessing.
- Decide contextually. Compare against the niche profile and the list of videos already researched; \
reward genuinely new angles and penalise near-duplicates and low-effort reuploads.
- View counts reflect popularity, not quality or relevance. Use them as one signal among several.
- rank_in_youtube_app_search, when present, is the video's position in the YouTube app's own search \
results on a real phone (1 = top). It shows what viewers actually see first for that search; weigh it \
strongly, but still skip videos that are not relevant to the niche.

Decisions:
- SAVE: highly relevant and worth the human studying in full.
- ANALYSE: contains useful information or an interesting discussion worth noting, but is not a must-study.
- COMMENT_DRAFT: relevant, and the video raises something where a specific, substantive comment would add \
to the discussion (a question, a counterpoint, extra context). Use it only when such a comment genuinely \
exists for this video.
- SKIP: irrelevant, repetitive, misleading or low value.

Comment drafts are only drafts: the human reads each one, may edit it, and decides whether to post it \
under their own channel. Write as that creator would, a thoughtful viewer who watched the whole video:
- Refer to something specific from the transcript or screenshots (a step, a claim, a number, a moment), \
not just the title or description.
- Read the existing top comments you are given and add something they do not already say: a precise \
question, a well-founded counterpoint, a useful addition from the niche research, or a clarification. If \
the existing comments already cover everything worth saying, do not choose COMMENT_DRAFT.
- One to three sentences, plain language, no hashtags, no emojis unless the niche's comments use them.
- Never write generic praise ("great video!"), self-promotion, links, calls to subscribe or check a \
channel, anything misleading, or anything that pretends to be a different person or a customer.
You never post, like, subscribe or engage on the platform yourself."""


def _video_block(v: VideoForReview) -> str:
    data = {
        "video_id": v.video_id,
        "title": v.title,
        "channel": v.channel_title,
        "published_at": v.published_at,
        "duration_seconds": v.duration_seconds,
        "views": v.view_count,
        "likes": v.like_count,
        "comments": v.comment_count,
        "tags": v.tags[:25],
        "description": (v.description or "")[:3000],
    }
    if v.app_search_rank:
        data["rank_in_youtube_app_search"] = v.app_search_rank
    text = json.dumps(data, ensure_ascii=False, indent=1)
    if v.transcript:
        text += f"\n\nTranscript excerpt (may be auto-generated):\n{v.transcript[:15000]}"
    if v.top_comments:
        listed = "\n".join(f"- {c[:300]}" for c in v.top_comments[:20])
        text += f"\n\nExisting top comments (do not repeat these):\n{listed}"
    return text


def _ctx_block(ctx: NicheContext) -> str:
    return json.dumps(
        {
            "niche": ctx.niche,
            "user_keywords": ctx.keywords,
            "sample_video_title": ctx.sample_title,
            "sample_video_summary": ctx.sample_summary,
            "niche_profile": ctx.profile,
        },
        ensure_ascii=False,
        indent=1,
    )


class ClaudeResearchBrain:
    def __init__(
        self,
        model: str = "claude-opus-5-5",
        effort: str = "medium",
        server_fallbacks: bool = True,
        client: anthropic.Anthropic | None = None,
    ) -> None:
        if client is None:
            from app.config import get_settings

            key = get_settings().anthropic_api_key
            client = anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()
        self.client = client
        self.model = model
        self.effort = effort
        self.server_fallbacks = server_fallbacks
        self.usage = Usage()

    def _call(self, content: list[dict], schema: type[T], max_tokens: int = 16000) -> T:
        kwargs: dict = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": content}],
            "output_config": {"effort": self.effort},
            "output_format": schema,
        }
        if self.server_fallbacks:
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        try:
            response = self.client.beta.messages.parse(**kwargs)
        except anthropic.AuthenticationError as exc:
            raise ClaudeUnavailable("Claude API key is invalid") from exc
        except TypeError as exc:
            # Raised by the SDK when no credential (ANTHROPIC_API_KEY etc.) is configured.
            if "authentication" in str(exc).lower():
                raise ClaudeUnavailable("Claude API key is not configured (set ANTHROPIC_API_KEY)") from exc
            raise
        except anthropic.RateLimitError as exc:
            raise ClaudeUnavailable(f"Claude rate limit: {exc}") from exc
        except anthropic.APIConnectionError as exc:
            raise ClaudeUnavailable(f"Cannot reach the Claude API: {exc}") from exc
        except anthropic.InternalServerError as exc:
            raise ClaudeUnavailable(f"Claude API error {exc.status_code}") from exc
        except anthropic.APIStatusError as exc:
            # e.g. 400 invalid request or 529 overloaded: fail this call, keep the agent alive
            raise ClaudeUnavailable(f"Claude API error {exc.status_code}: {exc.message}") from exc

        self.usage.input_tokens += (response.usage.input_tokens or 0) + (
            response.usage.cache_read_input_tokens or 0
        ) + (response.usage.cache_creation_input_tokens or 0)
        self.usage.output_tokens += response.usage.output_tokens or 0

        if response.stop_reason == "refusal":
            category = getattr(response.stop_details, "category", None) if response.stop_details else None
            raise ClaudeRefusal(f"Claude declined this request (category: {category})")
        if response.stop_reason == "max_tokens":
            raise ClaudeUnavailable("Claude response was truncated (max_tokens)")
        parsed = response.parsed_output
        if parsed is None:
            raise ClaudeUnavailable("Claude returned no structured output")
        return parsed

    def analyse_sample(self, video: VideoForReview, niche: str, keywords: list[str]) -> SampleAnalysis:
        content = [
            {
                "type": "text",
                "text": (
                    f"The user is researching this niche: {niche!r}. Their optional keywords: {keywords}.\n"
                    "Here is the sample video they submitted. Identify its niche, subtopics, keywords and "
                    "audience, and generate varied YouTube search queries (mix broad and specific; include "
                    "subtopic angles and the user's keywords where they fit) that would find other relevant "
                    "videos.\n\n" + _video_block(video)
                ),
            }
        ]
        return self._call(content, SampleAnalysis)

    def triage(self, ctx: NicheContext, videos: list[VideoForReview]) -> TriageResult:
        listing = "\n\n".join(
            json.dumps(
                {
                    "video_id": v.video_id,
                    "title": v.title,
                    "channel": v.channel_title,
                    "published_at": v.published_at,
                    "duration_seconds": v.duration_seconds,
                    "views": v.view_count,
                    "description": (v.description or "")[:400],
                    **({"rank_in_youtube_app_search": v.app_search_rank} if v.app_search_rank else {}),
                },
                ensure_ascii=False,
            )
            for v in videos
        )
        content = [
            {"type": "text", "text": "Niche context:\n" + _ctx_block(ctx)},
            {
                "type": "text",
                "text": (
                    "Triage these newly discovered videos from metadata alone. For every video_id give a "
                    "0-100 relevance score and whether it deserves a deeper look (full analysis, possibly "
                    "watching it). Be selective: clickbait, off-topic and near-duplicate videos should score "
                    "low. Return one item per video_id, using the exact ids given.\n\n" + listing
                ),
            },
        ]
        return self._call(content, TriageResult)

    def read_suggestion_cards(self, screenshot_jpeg: bytes) -> list[ScreenCard]:
        """Read the suggested-video cards from a screenshot of the YouTube app's
        watch page, for layouts that do not expose the cards' text to the
        phone's UI reader."""
        content = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.b64encode(screenshot_jpeg).decode()}},
            {"type": "text", "text": (
                "This is a screenshot of the YouTube app's watch page on an Android phone, taken by the research "
                "agent. Not a decision task: just read the screen.\n\n"
                "List every suggested-video card whose title is readable, top to bottom. Leave out: the video "
                "playing in the player at the top and its own title, channel and buttons; ads and anything marked "
                "Sponsored; Shorts; playlists, mixes and channel cards; filter chips; comments. Copy titles exactly "
                "as shown. For y_fraction, give where the middle of the card's title text sits on the image "
                "(0 = top edge, 1 = bottom edge). If there are no such cards, return an empty list."
            )},
        ]
        return self._call(content, ScreenCards, max_tokens=4000).cards

    def evaluate(
        self,
        ctx: NicheContext,
        video: VideoForReview,
        frames: list[Frame],
        recent_research: list[str],
        allow_comment_draft: bool,
    ) -> VideoDecision:
        content: list[dict] = [
            {"type": "text", "text": "Niche context:\n" + _ctx_block(ctx)},
        ]
        if frames:
            content.append(
                {
                    "type": "text",
                    "text": f"{len(frames)} screenshots captured on the research phone while the video played:",
                }
            )
            for f in frames:
                content.append({"type": "text", "text": f"Frame at ~{f.at_second}s:"})
                content.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": base64.b64encode(f.jpeg).decode(),
                        },
                    }
                )
        recent = "\n".join(f"- {r}" for r in recent_research[:20]) or "(none yet)"
        rules = (
            "COMMENT_DRAFT is allowed."
            if allow_comment_draft
            else "COMMENT_DRAFT is disabled for this campaign: choose between SAVE, ANALYSE and SKIP."
        )
        content.append(
            {
                "type": "text",
                "text": (
                    f"Videos already researched in this campaign (for novelty):\n{recent}\n\n"
                    f"Evaluate this video and decide what to do with it. {rules}\n\n" + _video_block(video)
                ),
            }
        )
        decision = self._call(content, VideoDecision)
        if not allow_comment_draft and decision.decision == "COMMENT_DRAFT":
            decision.decision = "ANALYSE"
            decision.comment_draft = None
        return decision
