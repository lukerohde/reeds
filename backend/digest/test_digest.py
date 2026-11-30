"""
Unit tests for digest handler pure functions — no DynamoDB, no AI required.

Run via:
    make test-digest
"""
import os
import json
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock

# Set env vars before importing the handler so module-level assignments don't KeyError
os.environ.setdefault('DYNAMODB_TABLE', 'test-table')
os.environ.setdefault('BUCKET_NAME', 'test-bucket')
os.environ.setdefault('AWS_DEFAULT_REGION', 'eu-west-1')
os.environ.setdefault('AWS_ACCESS_KEY_ID', 'test')
os.environ.setdefault('AWS_SECRET_ACCESS_KEY', 'test')

import handler as _h
from handler import select_candidates, build_curation_pool, read_time_label, build_html, article_anchor_id


def _art(author, i=0):
    return {
        'url':            f'https://example.com/{author.lower().replace(" ", "-")}/{i}',
        'author':         author,
        'title':          f'{author} post {i}',
        'published_date': f'2024-01-{max(1, 15 - i):02d}T00:00:00Z',
        'summary':        f'Summary {i}',
    }


# ── TestSelectCandidates ──────────────────────────────────────────────────────

class TestSelectCandidates:

    def test_no_cap_returns_first_n(self):
        articles = [_art('Alice', i) for i in range(30)]
        result = select_candidates(articles, pool_size=20, max_per_author=0)
        assert len(result) == 20
        assert result == articles[:20]

    def test_cap_limits_single_dominant_author(self):
        # 20 Simon articles — cap of 2 should yield only 2
        articles = [_art('Simon', i) for i in range(20)]
        result = select_candidates(articles, pool_size=20, max_per_author=2)
        assert len(result) == 2
        assert all(a['author'] == 'Simon' for a in result)

    def test_cap_enables_diversity(self):
        # 15 Simon (most recent) + 10 other authors — cap=2 lets others fill the pool
        articles = [_art('Simon', i) for i in range(15)]
        articles += [_art(f'Author{i}', 0) for i in range(10)]
        result = select_candidates(articles, pool_size=10, max_per_author=2)
        assert len(result) == 10
        simon_count = sum(1 for a in result if a['author'] == 'Simon')
        assert simon_count == 2

    def test_pool_size_is_respected(self):
        articles = [_art(f'Author{i}', 0) for i in range(30)]
        result = select_candidates(articles, pool_size=10, max_per_author=3)
        assert len(result) == 10

    def test_fewer_available_than_pool(self):
        # 3 Alice articles, cap=2, pool=20 → only 2 pass the cap
        articles = [_art('Alice', i) for i in range(3)]
        result = select_candidates(articles, pool_size=20, max_per_author=2)
        assert len(result) == 2

    def test_cap_zero_disables_cap(self):
        articles = [_art('Simon', i) for i in range(25)]
        result = select_candidates(articles, pool_size=20, max_per_author=0)
        assert len(result) == 20
        assert all(a['author'] == 'Simon' for a in result)

    def test_preserves_recency_order(self):
        # Articles are assumed sorted by date desc; cap picks the most recent ones
        articles = [_art('Simon', i) for i in range(5)] + [_art('Alice', i) for i in range(5)]
        result = select_candidates(articles, pool_size=10, max_per_author=2)
        simon_results = [a for a in result if a['author'] == 'Simon']
        assert simon_results[0]['url'] == _art('Simon', 0)['url']  # most recent first
        assert simon_results[1]['url'] == _art('Simon', 1)['url']

    def test_empty_input_returns_empty(self):
        assert select_candidates([], pool_size=20, max_per_author=2) == []

    def test_mixed_authors_all_under_cap(self):
        # 3 authors × 1 article each — all should be included
        articles = [_art('Alice', 0), _art('Bob', 0), _art('Carol', 0)]
        result = select_candidates(articles, pool_size=10, max_per_author=2)
        assert len(result) == 3


# ── TestReadTimeLabel ─────────────────────────────────────────────────────────

class TestReadTimeLabel:

    def test_zero_returns_empty(self):
        assert read_time_label(0) == ''

    def test_none_returns_empty(self):
        assert read_time_label(None) == ''

    def test_very_short_article(self):
        assert read_time_label(50) == '< 1 min read'

    def test_standard_article(self):
        # 600 words / 200 wpm = 3 minutes
        assert read_time_label(600) == '3 min read'

    def test_string_word_count(self):
        # DynamoDB stores numbers as Decimal or string
        assert read_time_label('400') == '2 min read'


# ── TestBuildHtml ─────────────────────────────────────────────────────────────

class TestBuildHtml:

    _article = {
        'url':            'https://example.com/article',
        'title':          'My Article Title',
        'author':         'Alice',
        'published_date': '2024-01-15T00:00:00Z',
        'summary':        'Key insight here.',
    }

    def test_contains_title_and_url(self):
        html = build_html([self._article], '2024-01-15', None)
        assert 'My Article Title' in html
        assert 'https://example.com/article' in html

    def test_contains_author(self):
        html = build_html([self._article], '2024-01-15', None)
        assert 'Alice' in html

    def test_contains_summary(self):
        html = build_html([self._article], '2024-01-15', None)
        assert 'Key insight here.' in html

    def test_prev_link_when_given(self):
        html = build_html([self._article], '2024-01-15', '2024-01-14')
        assert '← previous' in html
        assert '/digest/2024-01-14/' in html

    def test_no_prev_link_when_none(self):
        html = build_html([self._article], '2024-01-15', None)
        assert '← previous' not in html

    def test_heading_contains_date(self):
        html = build_html([self._article], '2024-01-15', None)
        assert '2024-01-15' in html

    def test_bold_markdown_rendered_as_strong(self):
        article = {**self._article, 'summary': '**TLDR:** Key insight here.'}
        html = build_html([article], '2024-01-15', None)
        assert '<strong>TLDR:</strong>' in html
        assert '**TLDR:**' not in html

    def test_italic_markdown_rendered_as_em(self):
        article = {**self._article, 'summary': 'Something *important* here.'}
        html = build_html([article], '2024-01-15', None)
        assert '<em>important</em>' in html
        assert '*important*' not in html

    def test_escapes_html_tags_in_summary(self):
        # Regression: a summary discussing literal HTML tags must NOT inject real
        # elements. A stray <table> from an LLM summary once flipped the browser
        # parser into table mode and hid every article after the first.
        article = {**self._article, 'summary': 'Use tags like <table> and <canvas>.'}
        html = build_html([article], '2024-01-15', None)
        assert '&lt;table&gt;' in html
        assert '&lt;canvas&gt;' in html
        assert '<table>' not in html  # template has none, so this is the injected tag

    def test_escaping_preserves_markdown(self):
        # Escaping must happen before markdown conversion, so bold/italic still work.
        article = {**self._article, 'summary': 'Wrap **<table>** in *<div>*.'}
        html = build_html([article], '2024-01-15', None)
        assert '<strong>&lt;table&gt;</strong>' in html
        assert '<em>&lt;div&gt;</em>' in html

    def test_escapes_html_tags_in_title(self):
        article = {**self._article, 'title': 'Evil <script>alert(1)</script> title'}
        html = build_html([article], '2024-01-15', None)
        assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html
        assert 'alert(1)</script>' not in html

    def test_escapes_html_tags_in_detail(self):
        article = {**self._article, 'detail': 'Example: <table> based layout.'}
        html = build_html([article], '2024-01-15', None)
        assert '&lt;table&gt;' in html
        assert '<table>' not in html

    def test_article_has_anchor_id_for_deep_linking(self):
        anchor_id = article_anchor_id(self._article['url'])
        html = build_html([self._article], '2024-01-15', None)
        assert f'<article id="{anchor_id}">' in html

    def test_share_button_carries_deep_link_data(self):
        anchor_id = article_anchor_id(self._article['url'])
        html = build_html([self._article], '2024-01-15', None)
        assert 'class="share-btn"' in html
        assert f'data-id="{anchor_id}"' in html
        assert 'data-page="/digest/2024-01-15/"' in html
        assert 'data-title="My Article Title"' in html

    def test_share_button_summary_strips_markdown(self):
        article = {**self._article, 'summary': '**TLDR:** *Key* insight here.'}
        html = build_html([article], '2024-01-15', None)
        assert 'data-summary="TLDR: Key insight here."' in html


# ── TestMakeSummaryWordCount ──────────────────────────────────────────────────

class TestMakeSummaryWordCount:
    """make_summary selects verbatim/excerpt for short articles, TLDR for long ones."""

    def _mock_response(self, text):
        resp = MagicMock()
        resp.content = [MagicMock(text=text)]
        return resp

    def test_short_content_prompt_is_explanatory(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('Explanation.')
            _h.make_summary('Title', 'Author', 'Short article.', word_count=100)
        content = mock_ai.messages.create.call_args[1]['messages'][0]['content']
        assert any(w in content.lower() for w in ('explain', 'sentence', 'substance', 'matters'))

    def test_long_content_prompt_uses_tldr_approach(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('TLDR.')
            _h.make_summary('Title', 'Author', 'Long article. ' * 100, word_count=600)
        content = mock_ai.messages.create.call_args[1]['messages'][0]['content']
        assert any(w in content.lower() for w in ('tldr', 'distil', 'distill', 'insight'))

    def test_missing_word_count_defaults_to_short_approach(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('Summary.')
            _h.make_summary('Title', 'Author', 'Content.')
        content = mock_ai.messages.create.call_args[1]['messages'][0]['content']
        assert any(w in content.lower() for w in ('explain', 'sentence', 'substance', 'matters'))

    def test_exactly_at_threshold_uses_long_approach(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('TLDR.')
            _h.make_summary('Title', 'Author', 'Content', word_count=_h.SUMMARISE_LONG_THRESHOLD)
        content = mock_ai.messages.create.call_args[1]['messages'][0]['content']
        assert any(w in content.lower() for w in ('tldr', 'distil', 'distill', 'insight'))


# ── TestGeminiSummariseVideo ──────────────────────────────────────────────────

class TestGeminiSummariseVideo:
    """gemini_summarise_video calls Gemini REST endpoint and returns the summary text."""


    def _json_resp(self, summary, detail=None):
        payload = json.dumps({'summary': summary, 'detail': detail})
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            'candidates': [{'content': {'parts': [{'text': payload}]}, 'finishReason': 'STOP'}],
            # A real reply reports the video tokens it ingested; without them the
            # summary is treated as ungrounded.
            'usageMetadata': {'promptTokenCount': 50000},
        }
        return mock_resp

    def test_returns_summary_on_success(self):
        with patch.object(_h, 'GEMINI_API_KEY', 'test-key'), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Summarise this.'), \
             patch('handler.requests') as mock_requests, \
             patch('builtins.print'):
            mock_requests.post.return_value = self._json_resp('Great video.')
            summary, detail, _ = _h.gemini_summarise_video('https://www.youtube.com/watch?v=abc123')
        assert summary == 'Great video.'
        assert detail == ''

    def test_returns_detail_when_present(self):
        with patch.object(_h, 'GEMINI_API_KEY', 'test-key'), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Summarise this.'), \
             patch('handler.requests') as mock_requests, \
             patch('builtins.print'):
            mock_requests.post.return_value = self._json_resp('Short summary.', 'Long detail paragraph one.\n\nParagraph two.')
            summary, detail, _ = _h.gemini_summarise_video('https://www.youtube.com/watch?v=abc123')
        assert summary == 'Short summary.'
        assert detail == 'Long detail paragraph one.\n\nParagraph two.'

    def test_strips_markdown_code_fence(self):
        payload = '```json\n{"summary": "Fenced.", "detail": null}\n```'
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            'candidates': [{'content': {'parts': [{'text': payload}]}, 'finishReason': 'STOP'}],
            'usageMetadata': {'promptTokenCount': 50000},
        }
        with patch.object(_h, 'GEMINI_API_KEY', 'test-key'), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Summarise this.'), \
             patch('handler.requests') as mock_requests, \
             patch('builtins.print'):
            mock_requests.post.return_value = mock_resp
            summary, detail, _ = _h.gemini_summarise_video('https://www.youtube.com/watch?v=abc123')
        assert summary == 'Fenced.'
        assert detail == ''

    def test_sends_youtube_url_and_thinking_disabled(self):
        with patch.object(_h, 'GEMINI_API_KEY', 'test-key'), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Summarise this.'), \
             patch('handler.requests') as mock_requests, \
             patch('builtins.print'):
            mock_requests.post.return_value = self._json_resp('Summary.')
            _h.gemini_summarise_video('https://www.youtube.com/watch?v=abc123')
        _, kwargs = mock_requests.post.call_args
        body = kwargs['json']
        file_uri = body['contents'][0]['parts'][0]['fileData']['fileUri']
        assert file_uri == 'https://www.youtube.com/watch?v=abc123'
        assert body['generationConfig']['thinkingConfig']['thinkingBudget'] == 0

    def test_returns_empty_when_no_api_key(self):
        with patch.object(_h, 'GEMINI_API_KEY', ''), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Summarise this.'):
            summary, detail, _ = _h.gemini_summarise_video('https://www.youtube.com/watch?v=abc123')
        assert summary == ''
        assert detail == ''

    def test_returns_empty_on_http_error(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.raise_for_status.side_effect = Exception('HTTP 500')
        with patch.object(_h, 'GEMINI_API_KEY', 'test-key'), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Summarise this.'), \
             patch('handler.requests') as mock_requests, \
             patch('handler.time.sleep'), \
             patch('builtins.print'):
            mock_requests.post.return_value = mock_resp
            summary, detail, _ = _h.gemini_summarise_video('https://www.youtube.com/watch?v=abc123')
        assert summary == ''
        assert detail == ''

    def test_bad_request_is_not_retried(self):
        # 4xx other than 429 is a permanent problem (bad key, bad URL) — retrying
        # only burns quota, so it fails fast.
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.raise_for_status.side_effect = Exception('HTTP 400')
        with patch.object(_h, 'GEMINI_API_KEY', 'test-key'), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Summarise this.'), \
             patch('handler.requests') as mock_requests, \
             patch('handler.time.sleep') as mock_sleep, \
             patch('builtins.print'):
            mock_requests.post.return_value = mock_resp
            summary, detail, _ = _h.gemini_summarise_video('https://www.youtube.com/watch?v=abc123')
        assert summary == ''
        assert mock_sleep.call_count == 0

    def test_permanent_failure_is_reported(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.raise_for_status.side_effect = Exception('HTTP 400')
        with patch.object(_h, 'GEMINI_API_KEY', 'test-key'), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Summarise this.'), \
             patch('handler.requests') as mock_requests, \
             patch('builtins.print'):
            mock_requests.post.return_value = mock_resp
            result = _h.gemini_summarise_video('https://www.youtube.com/watch?v=abc123')
        assert result == ('', '', True)

    def test_429_blocks_the_rest_of_the_run(self):
        # One quota error means every further call this run fails the same way.
        with patch.object(_h, 'GEMINI_API_KEY', 'k'), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Summarise.'), \
             patch.object(_h, 'GEMINI_BACKOFF_SECONDS', 0), \
             patch('handler.requests') as mock_requests, \
             patch('handler.time.sleep'), \
             patch('builtins.print'):
            mock_requests.post.return_value = _gemini_http_error(429)
            _h.gemini_summarise_video('https://youtu.be/x')
            assert _h.gemini_available() is False
            before = mock_requests.post.call_count
            _h.gemini_summarise_video('https://youtu.be/y')
            assert mock_requests.post.call_count == before  # no further calls
        _h.reset_run_state()


# ── TestRelevancePrompt ───────────────────────────────────────────────────────

class TestRelevancePrompt:
    """Verify the relevance prompt uses a 1-5 scoring scale."""

    def test_prompt_uses_numeric_scale(self):
        prompt = _h.RELEVANCE_CHECK
        assert '1' in prompt and '5' in prompt

    def test_prompt_rejects_minor_versions_at_low_score(self):
        prompt = _h.RELEVANCE_CHECK.lower()
        assert 'minor' in prompt or 'version bump' in prompt or 'changelog' in prompt

    def test_prompt_scores_major_ai_launches_high(self):
        prompt = _h.RELEVANCE_CHECK.lower()
        assert 'major' in prompt or 'ai' in prompt


# ── TestScoreRelevance ───────────────────────────────────────────────────────

class TestScoreRelevance:
    """score_relevance parses a 1-5 digit from Haiku's response."""

    def _mock_response(self, text):
        resp = MagicMock()
        resp.content = [MagicMock(text=text)]
        return resp

    def test_parses_digit(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('4')
            assert _h.score_relevance('Title', 'Content') == 4

    def test_clamps_high(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('7')
            assert _h.score_relevance('Title', 'Content') == 5

    def test_clamps_low(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('0')
            assert _h.score_relevance('Title', 'Content') == 1

    def test_falls_back_on_yes(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('yes')
            assert _h.score_relevance('Title', 'Content') == 3

    def test_returns_zero_on_no(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('no')
            assert _h.score_relevance('Title', 'Content') == 0

    def test_returns_zero_on_garbage(self):
        with patch.object(_h, 'ai') as mock_ai:
            mock_ai.messages.create.return_value = self._mock_response('maybe')
            assert _h.score_relevance('Title', 'Content') == 0


# ── TestBuildCurationPool ────────────────────────────────────────────────────

class TestBuildCurationPool:
    """build_curation_pool sorts by score DESC then date DESC, with author cap."""

    def test_sorts_by_score_desc(self):
        articles = [
            {**_art('Alice', 0), 'status': 'relevant', 'relevance_score': 3},
            {**_art('Bob', 0), 'status': 'relevant', 'relevance_score': 5},
            {**_art('Carol', 0), 'status': 'relevant', 'relevance_score': 4},
        ]
        result = build_curation_pool(articles, pool_size=10, max_per_author=0)
        assert result[0]['author'] == 'Bob'
        assert result[1]['author'] == 'Carol'
        assert result[2]['author'] == 'Alice'

    def test_same_score_sorted_by_date_desc(self):
        old = {**_art('Alice', 0), 'status': 'relevant', 'relevance_score': 4,
               'published_date': '2024-01-01T00:00:00Z'}
        new = {**_art('Bob', 0), 'status': 'relevant', 'relevance_score': 4,
               'published_date': '2024-06-15T00:00:00Z'}
        result = build_curation_pool([old, new], pool_size=10, max_per_author=0)
        # Same score → newer first (date DESC means higher string sorts first)
        assert result[0]['author'] == 'Bob'
        assert result[1]['author'] == 'Alice'

    def test_applies_author_cap(self):
        articles = [
            {**_art('Alice', i), 'status': 'relevant', 'relevance_score': 5}
            for i in range(10)
        ]
        result = build_curation_pool(articles, pool_size=20, max_per_author=2)
        assert len(result) == 2

    def test_respects_pool_size(self):
        articles = [
            {**_art(f'Author{i}', 0), 'status': 'relevant', 'relevance_score': 4}
            for i in range(50)
        ]
        result = build_curation_pool(articles, pool_size=30, max_per_author=0)
        assert len(result) == 30

    def test_only_includes_relevant(self):
        articles = [
            {**_art('Alice', 0), 'status': 'relevant', 'relevance_score': 4},
            {**_art('Bob', 0), 'status': 'ignored', 'relevance_score': 1},
            {**_art('Carol', 0)},  # unprocessed, no status
        ]
        result = build_curation_pool(articles, pool_size=10, max_per_author=0)
        assert len(result) == 1
        assert result[0]['author'] == 'Alice'

    def test_legacy_articles_default_to_score_3(self):
        legacy = {**_art('Alice', 0), 'status': 'relevant'}  # no relevance_score
        scored = {**_art('Bob', 0), 'status': 'relevant', 'relevance_score': 4}
        result = build_curation_pool([legacy, scored], pool_size=10, max_per_author=0)
        assert result[0]['author'] == 'Bob'  # score 4 beats default 3
        assert result[1]['author'] == 'Alice'

    def test_high_score_old_beats_low_score_new(self):
        old_gem = {**_art('Alice', 0), 'status': 'relevant', 'relevance_score': 5,
                   'published_date': '2020-01-01T00:00:00Z'}
        new_junk = {**_art('Bob', 0), 'status': 'relevant', 'relevance_score': 2,
                    'published_date': '2026-06-25T00:00:00Z'}
        result = build_curation_pool([old_gem, new_junk], pool_size=10, max_per_author=0)
        assert result[0]['author'] == 'Alice'

    def test_empty_input(self):
        assert build_curation_pool([], pool_size=10, max_per_author=2) == []


# ── TestIgnoredArticlesExcluded ──────────────────────────────────────────────

class TestIgnoredArticlesExcluded:
    """Verify that ignored articles are filtered out before candidate selection."""

    def test_ignored_articles_excluded_from_candidates(self):
        ignored = [
            {**_art('Alice', i), 'status': 'ignored', 'served_date': ''}
            for i in range(10)
        ]
        unprocessed = [
            {**_art('Bob', i), 'served_date': ''}
            for i in range(10)
        ]
        combined = ignored + unprocessed
        filtered = [i for i in combined if i.get('status') != 'ignored']
        result = select_candidates(filtered, pool_size=20, max_per_author=2)
        assert all(a.get('status') != 'ignored' for a in result)
        assert len(result) == 2  # Bob capped at 2

    def test_relevant_unserved_still_included(self):
        relevant = [
            {**_art('Alice', i), 'status': 'relevant', 'served_date': ''}
            for i in range(5)
        ]
        unprocessed = [
            {**_art('Bob', i), 'served_date': ''}
            for i in range(5)
        ]
        combined = relevant + unprocessed
        filtered = [i for i in combined if i.get('status') != 'ignored']
        result = select_candidates(filtered, pool_size=20, max_per_author=2)
        assert len(result) == 4  # 2 Alice + 2 Bob


# ── TestParseSummaryPayload ──────────────────────────────────────────────────

class TestParseSummaryPayload:
    """The shared {summary, detail} payload is parsed tolerantly.

    Production showed two shapes that used to throw the whole summary away:
    JSON wrapped in ``` fences, and JSON truncated mid-`detail` because the reply
    hit the output budget.
    """

    def test_plain_json(self):
        summary, detail = _h.parse_summary_payload('{"summary": "Core idea.", "detail": null}')
        assert summary == 'Core idea.'
        assert detail == ''

    def test_code_fenced_json(self):
        summary, detail = _h.parse_summary_payload('```json\n{"summary": "Fenced.", "detail": "Body."}\n```')
        assert summary == 'Fenced.'
        assert detail == 'Body.'

    def test_truncated_json_salvages_summary(self):
        # Regression: Gemini hit maxOutputTokens mid-detail; the JSON is invalid
        # but the summary field (which comes first) is complete and usable.
        text = '{"summary": "Jev is a semi-deterministic AI primitive for classification.", "detail": "Long prose that never'
        summary, detail = _h.parse_summary_payload(text)
        assert summary == 'Jev is a semi-deterministic AI primitive for classification.'
        assert detail == ''

    def test_truncated_json_salvages_escaped_quotes(self):
        text = '{"summary": "He said \\"ship it\\" twice.", "detail": "cut'
        summary, _ = _h.parse_summary_payload(text)
        assert summary == 'He said "ship it" twice.'

    def test_garbage_returns_empty(self):
        assert _h.parse_summary_payload('I cannot access this video.') == ('', '')

    def test_empty_returns_empty(self):
        assert _h.parse_summary_payload('') == ('', '')

    def test_null_sentinel_detail_becomes_empty(self):
        summary, detail = _h.parse_summary_payload('{"summary": "S.", "detail": "None"}')
        assert summary == 'S.'
        assert detail == ''


# ── TestGeminiRetry ──────────────────────────────────────────────────────────

def _gemini_ok(summary='Summary.', detail=None, tokens=50000):
    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        'candidates': [{'content': {'parts': [{'text': json.dumps({'summary': summary, 'detail': detail})}]},
                        'finishReason': 'STOP'}],
        'usageMetadata': {'promptTokenCount': tokens},
    }
    return resp


def _gemini_http_error(status):
    resp = MagicMock()
    resp.status_code = status
    resp.raise_for_status.side_effect = Exception(f'HTTP {status}')
    return resp


class TestGeminiRetry:
    """Transient Gemini failures are retried; an ungrounded reply is discarded."""

    def _call(self, responses):
        _h.reset_run_state()
        with patch.object(_h, 'GEMINI_API_KEY', 'k'), \
             patch.object(_h, 'YOUTUBE_SUMMARISE', 'Title: {title}\nAuthor: {author}\n\n{text}'), \
             patch.object(_h, 'GEMINI_BACKOFF_SECONDS', 0), \
             patch('handler.requests') as mock_requests, \
             patch('handler.time.sleep') as mock_sleep, \
             patch('builtins.print'):
            mock_requests.post.side_effect = responses
            result = _h.gemini_summarise_video('https://youtu.be/x', 'Title', 'Author')
        return result, mock_requests, mock_sleep

    def test_429_is_not_retried_in_run_and_blocks_the_run(self):
        # Retrying into an exhausted quota is exactly the "smashing" to avoid:
        # one 429 stops Gemini work for the rest of the run.
        result, mock_requests, mock_sleep = self._call([_gemini_http_error(429), _gemini_ok('Recovered.')])
        assert result == ('', '', False)
        assert mock_requests.post.call_count == 1
        assert mock_sleep.call_count == 0

    def test_retries_after_server_error_then_succeeds(self):
        result, mock_requests, mock_sleep = self._call([_gemini_http_error(503), _gemini_ok('Recovered.')])
        assert result[0] == 'Recovered.'
        assert mock_requests.post.call_count == 2
        assert mock_sleep.call_count == 1

    def test_retries_after_truncated_json(self):
        truncated = MagicMock()
        truncated.status_code = 200
        truncated.raise_for_status.return_value = None
        truncated.json.return_value = {
            'candidates': [{'content': {'parts': [{'text': 'not json at all'}]}, 'finishReason': 'STOP'}],
            'usageMetadata': {'promptTokenCount': 40000},
        }
        result, mock_requests, _ = self._call([truncated, _gemini_ok('Second try.')])
        assert result[0] == 'Second try.'
        assert mock_requests.post.call_count == 2

    def test_gives_up_after_all_attempts(self):
        result, mock_requests, _ = self._call([_gemini_http_error(503)] * _h.GEMINI_ATTEMPTS)
        assert result[:2] == ('', '')
        assert result[2] is False
        assert mock_requests.post.call_count == _h.GEMINI_ATTEMPTS

    def test_does_not_retry_ungrounded_reply(self):
        # Gemini answered from the prompt alone (no video tokens) — a guess, not a
        # summary. Retrying it would just burn quota.
        result, mock_requests, _ = self._call([_gemini_ok('Plausible nonsense.', tokens=120)])
        assert result == ('', '', True)
        assert mock_requests.post.call_count == 1

    def test_sends_title_and_author_to_gemini(self):
        _, mock_requests, _ = self._call([_gemini_ok()])
        body = mock_requests.post.call_args[1]['json']
        prompt = body['contents'][0]['parts'][1]['text']
        assert 'Title: Title' in prompt
        assert 'Author: Author' in prompt

    def test_requests_json_output_mode(self):
        _, mock_requests, _ = self._call([_gemini_ok()])
        cfg = mock_requests.post.call_args[1]['json']['generationConfig']
        assert cfg['responseMimeType'] == 'application/json'
        assert cfg['maxOutputTokens'] >= 4096


# ── TestSummaryIntegrity ─────────────────────────────────────────────────────

def _yt(status='', attempts=None, content='', summary=''):
    item = {
        'url': 'https://www.youtube.com/watch?v=abc',
        'author': 'Nate B Jones',
        'title': 'A video',
        'source': 'youtube',
        'video_id': 'abc',
        'content': content,
        'summary': summary,
        'served_date': '',
        'published_date': '2026-11-29T00:00:00Z',
    }
    if status:
        item['status'] = status
    if attempts is not None:
        item['summary_attempts'] = attempts
    return item


class TestSummaryIntegrity:
    """Nothing is published without a summary; failures are retried, not served."""

    def setUp(self):
        _h._remaining_time_ms = None

    def _run(self, item, gemini=('', '', False), score=4):
        _h.reset_run_state()
        with patch.object(_h, 'table') as mock_table, \
             patch.object(_h, 'gemini_summarise_video', return_value=gemini) as mock_gemini, \
             patch.object(_h, 'score_relevance', return_value=score), \
             patch.object(_h, 'make_summary', return_value='Blog summary.'), \
             patch.object(_h, 'make_youtube_summary', return_value=('Transcript summary.', '')), \
             patch('builtins.print'):
            _h.transform([item])
        return mock_table, mock_gemini

    def _update_kwargs(self, mock_table):
        return mock_table.update_item.call_args[1]

    def test_failed_youtube_summary_is_not_marked_relevant(self):
        mock_table, _ = self._run(_yt(), gemini=('', '', False))
        kwargs = self._update_kwargs(mock_table)
        assert kwargs['ExpressionAttributeValues'][':s'] == 'needs_summary'
        assert kwargs['ExpressionAttributeValues'][':a'] == 1
        assert 'summary = ' not in kwargs['UpdateExpression']

    def test_failed_item_is_never_served(self):
        mock_table, _ = self._run(_yt())
        assert 'served_date' not in self._update_kwargs(mock_table)['UpdateExpression']

    def test_attempts_increment_from_previous_count(self):
        mock_table, _ = self._run(_yt(status='needs_summary', attempts=2))
        assert self._update_kwargs(mock_table)['ExpressionAttributeValues'][':a'] == 3

    def test_retires_after_max_attempts(self):
        mock_table, _ = self._run(_yt(status='needs_summary', attempts=_h.SUMMARY_MAX_ATTEMPTS - 1))
        assert self._update_kwargs(mock_table)['ExpressionAttributeValues'][':s'] == 'no_summary'

    def test_retry_that_succeeds_marks_relevant_and_clears_attempts(self):
        mock_table, _ = self._run(_yt(status='needs_summary', attempts=1), gemini=('Recovered summary.', '', False))
        kwargs = self._update_kwargs(mock_table)
        assert kwargs['ExpressionAttributeValues'][':s'] == 'relevant'
        assert kwargs['ExpressionAttributeValues'][':m'] == 'Recovered summary.'
        assert 'REMOVE summary_attempts' in kwargs['UpdateExpression']

    def test_already_summarised_item_is_skipped(self):
        mock_table, mock_gemini = self._run(_yt(status='relevant', summary='Already done.'))
        mock_table.update_item.assert_not_called()
        mock_gemini.assert_not_called()

    def test_legacy_relevant_blank_item_is_reprocessed(self):
        _, mock_gemini = self._run(_yt(status='relevant', summary=''), gemini=('Healed.', '', False))
        mock_gemini.assert_called_once()

    def test_blog_without_content_stays_pending(self):
        item = {'url': 'https://x/1', 'author': 'A', 'title': 'T', 'source': 'blog',
                'content': '', 'served_date': '', 'published_date': '2026-11-29T00:00:00Z'}
        mock_table, _ = self._run(item)
        assert self._update_kwargs(mock_table)['ExpressionAttributeValues'][':s'] == 'needs_summary'

    def test_ignored_item_is_marked_ignored_not_pending(self):
        mock_table, _ = self._run(_yt(), gemini=('A summary.', '', False), score=1)
        assert self._update_kwargs(mock_table)['ExpressionAttributeValues'][':s'] == 'ignored'

    def test_time_budget_stops_before_making_a_call(self):
        _h._remaining_time_ms = lambda: 30_000  # 30s left, below the 120s floor
        try:
            mock_table, mock_gemini = self._run(_yt())
            mock_gemini.assert_not_called()
            mock_table.update_item.assert_not_called()
        finally:
            _h._remaining_time_ms = None


class TestPublishGate:
    """No summary, no article — enforced at the pool, the curator and the page."""

    def test_publishable_drops_blank_summaries(self):
        arts = [
            {**_art('Alice', 0), 'summary': 'Real.'},
            {**_art('Bob', 1), 'summary': '   '},
            {**_art('Carol', 2)},
        ]
        arts[2].pop('summary')
        assert [a['author'] for a in _h.publishable(arts)] == ['Alice']

    def test_curation_pool_excludes_relevant_items_without_summary(self):
        arts = [
            {**_art('Alice', 0), 'status': 'relevant', 'relevance_score': 5, 'summary': ''},
            {**_art('Bob', 1), 'status': 'relevant', 'relevance_score': 4, 'summary': 'Good.'},
        ]
        pool = build_curation_pool(arts, pool_size=10, max_per_author=0)
        assert [a['author'] for a in pool] == ['Bob']


class TestSelectBatch:
    """New items are processed first; the pending backlog retries in bounded batches."""

    def test_new_items_come_before_retries(self):
        new = [{**_art('New', i), 'served_date': ''} for i in range(2)]
        retries = [{**_art('Old', i), 'served_date': '', 'status': 'needs_summary',
                    'summary_attempts': 1} for i in range(2)]
        batch = _h.select_batch(retries + new)
        assert [i['author'] for i in batch[:2]] == ['New', 'New']

    def test_retries_are_capped(self):
        retries = [{**_art(f'Old{i}', 0), 'served_date': '', 'status': 'needs_summary',
                    'summary_attempts': 1} for i in range(25)]
        batch = _h.select_batch(retries)
        assert len(batch) == _h.SUMMARY_RETRY_POOL

    def test_ignored_and_done_items_are_not_selected(self):
        items = [
            {**_art('Done', 0), 'served_date': '', 'status': 'relevant', 'summary': 'Done.'},
            {**_art('Dead', 1), 'served_date': '', 'status': 'no_summary', 'summary_attempts': 5},
        ]
        assert _h.select_batch(items) == []


# ── TestRetrySchedule ────────────────────────────────────────────────────────

class TestRetrySchedule:
    """A failing item costs a handful of calls over two weeks — never one a day forever."""

    def setUp(self):
        _h.reset_run_state()
        _h._remaining_time_ms = None

    def _mark(self, item, permanent=False):
        with patch.object(_h, 'table') as mock_table, patch('builtins.print'):
            _h._mark_pending(item, 'test', permanent=permanent)
        return mock_table.update_item.call_args[1]

    def test_first_failure_is_rescheduled_one_day_out(self):
        kw = self._mark(_yt())
        v = kw['ExpressionAttributeValues']
        assert v[':s'] == 'needs_summary'
        assert v[':a'] == 1
        assert v[':n'] == (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()

    def test_second_failure_waits_three_days(self):
        v = self._mark(_yt(status='needs_summary', attempts=1))['ExpressionAttributeValues']
        assert v[':n'] == (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()

    def test_permanent_failure_retires_immediately(self):
        v = self._mark(_yt(), permanent=True)['ExpressionAttributeValues']
        assert v[':s'] == 'no_summary'
        assert v[':n'] == ''

    def test_last_allowed_attempt_retires(self):
        v = self._mark(_yt(status='needs_summary', attempts=_h.SUMMARY_MAX_ATTEMPTS - 1))['ExpressionAttributeValues']
        assert v[':s'] == 'no_summary'

    def test_item_not_due_is_not_retried(self):
        item = {**_art('Old', 0), 'status': 'needs_summary', 'summary_attempts': 1,
                'next_summary_attempt': '2099-01-01'}
        assert _h.select_batch([item], today='2026-11-30') == []

    def test_item_due_is_retried(self):
        item = {**_art('Old', 0), 'status': 'needs_summary', 'summary_attempts': 1,
                'next_summary_attempt': '2026-11-30'}
        assert len(_h.select_batch([item], today='2026-11-30')) == 1

    def test_permanent_failure_marks_no_summary_and_never_serves(self):
        item = _yt()
        with patch.object(_h, 'table') as mock_table, \
             patch.object(_h, 'gemini_summarise_video', return_value=('', '', True)), \
             patch('builtins.print'):
            _h.transform([item])
        kw = mock_table.update_item.call_args[1]
        assert kw['ExpressionAttributeValues'][':s'] == 'no_summary'
        assert 'served_date' not in kw['UpdateExpression']
