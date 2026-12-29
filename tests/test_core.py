# -*- coding: utf-8 -*-
"""Офлайн-тесты ядра StreamCutter (запуск: python -m unittest discover tests -v)."""
from __future__ import annotations

import array
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clipper import audio_censor, editor, titles  # noqa: E402
from clipper.chat_analyzer import analyze_chat, detect_donations, is_donation, top_phrase  # noqa: E402
from clipper.profanity import ProfanityFilter, profane_intervals  # noqa: E402
from clipper.twitch_gql import detect_input, normalize_login, parse_clip_slug, parse_vod_id  # noqa: E402


class ProfanityTests(unittest.TestCase):
    def setUp(self):
        self.pf = ProfanityFilter("")

    def test_detects_and_masks(self):
        text = "Блять, это пиздец, а не стрим"
        self.assertTrue(self.pf.contains(text))
        masked = self.pf.mask(text)
        self.assertEqual(masked, "Б****, это п*****, а не стрим")
        self.assertFalse(self.pf.contains(masked))

    def test_word_matches(self):
        for word in ("ебать", "уебище", "наебать", "разъебать", "хуйня", "хули", "блядь", "сука", "мудак", "пиздец", "fucking", "SHIT"):
            self.assertTrue(self.pf.word_matches(word), word)

    def test_no_false_positives(self):
        for word in ("тебе", "учебник", "лебеда", "сукно", "потребность", "себя", "поезд", "улыбка", "ребёнок"):
            self.assertFalse(self.pf.word_matches(word), word)

    def test_extra_words_and_regex(self):
        pf = ProfanityFilter("хер, re:бл[яе]т+")
        self.assertTrue(pf.word_matches("херня"))
        self.assertTrue(pf.word_matches("блят"))
        self.assertFalse(pf.word_matches("блут"))
        self.assertEqual(pf.mask("херня"), "х****")

    def test_profane_intervals(self):
        words = [
            {"start": 1.0, "end": 1.4, "word": "привет"},
            {"start": 1.5, "end": 1.9, "word": "блять,"},
            {"start": 2.0, "end": 2.4, "word": "пиздец"},
        ]
        spans = profane_intervals(words, self.pf)
        self.assertEqual(len(spans), 1)  # соседние матерные слова склеились
        self.assertLessEqual(spans[0][0], 1.45)
        self.assertGreaterEqual(spans[0][1], 2.48)

        # слово без мата между ругательствами не даёт склеить интервалы
        words2 = [
            {"start": 1.5, "end": 1.9, "word": "блять,"},
            {"start": 2.0, "end": 2.3, "word": "ну"},
            {"start": 2.4, "end": 2.8, "word": "пиздец"},
        ]
        self.assertEqual(len(profane_intervals(words2, self.pf)), 2)


    def test_expanded_dictionary_and_translit(self):
        pf = ProfanityFilter("")
        for word in ("похуй", "охуеть", "распиздяй", "долбоёб", "херня", "хер", "педик", "blyat", "pizdec", "dolboeb"):
            self.assertTrue(pf.word_matches(word), word)
        for word in ("хутор", "похудел", "хлеб", "сукно", "пиджак", "педикюр", "Херсон", "херувим", "херес"):
            self.assertFalse(pf.word_matches(word), word)
        self.assertEqual(pf.mask("долбоёб"), "д******")

    def test_obfuscated_profanity_and_cache(self):
        pf = ProfanityFilter("")
        for word in ("бл*ть", "с-у-к-а", "хyй", "пuздец", "f*cking", "бляяять"):
            self.assertTrue(pf.word_matches(word), word)
        self.assertFalse(pf.word_matches("хлеб"))
        masked = pf.mask("бл*ть и с-у-к-а")
        self.assertIn("*", masked)
        self.assertNotIn("бл*ть", masked)
        # Повторный вызов берёт результат из кэша.
        self.assertTrue(pf.word_matches("Бл*ть"))
        self.assertIn("бл*ть", pf._word_cache)


class NewFixesTests(unittest.TestCase):
    def test_noise_filter(self):
        from clipper.profanity import is_noise_word, strip_whisper_noise

        self.assertEqual(strip_whisper_noise("Привет *звук птиц* как дела [Музыка] ♪"), "Привет как дела")
        self.assertTrue(is_noise_word("*звук*"))
        self.assertTrue(is_noise_word("[Музыка]"))
        self.assertTrue(is_noise_word("♪"))
        self.assertFalse(is_noise_word("привет"))

    def test_history_remove(self):
        from clipper import history

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(history, "HISTORY_PATH", Path(tmp) / "history.json"):
                history.add_history({"id": "abc123", "title": "Тест"})
                history.add_history({"id": "def456", "title": "Второй"})
                self.assertTrue(history.remove_history("abc123"))
                self.assertFalse(history.remove_history("abc123"))
                self.assertEqual([r["id"] for r in history.load_history()], ["def456"])

    def test_long_titles_from_complete_sentences(self):
        from clipper import titles
        from clipper.profanity import ProfanityFilter

        pf = ProfanityFilter("")
        base_ctx = {
            "channel": "lagoda1337", "channel_display": "lagoda1337", "game": "Just Chatting",
            "kind": "long", "duration_minutes": 8.0, "top_phrase": "",
            "reasons": [], "source_title": "",
        }
        story = titles.fallback_long_bundle(dict(base_ctx, transcript=(
            "Ча-ча-ча! Так, что там? Россия категорически осуждает применение силы. "
            "А сегодня уже американскиестребители сбросили 32 высокоточных снаряда на кубу."
        )), pf)
        self.assertNotIn("американскиестребители", story["title"] + " " + story["topic"])
        self.assertTrue(story["topic"])
        self.assertEqual(
            titles._prepare_headline(
                "А сегодня уже американскиестребители сбросили 32 высокоточных снаряда на кубу.", pf,
            ),
            "Американские истребители сбросили 32 высокоточных снаряда на Кубу",
        )
        self.assertLessEqual(len(story["title"]), 88)
        self.assertNotIn(" .", story["description"])

        quote = titles.fallback_long_bundle(dict(base_ctx, transcript=(
            "а теперь расскажи-ка откуда у тебя эти деньги я говорю вы чё подтверждение дали "
            "они такие ну ладно все разбанили"
        )), pf)
        self.assertIn("Расскажи-ка", quote["title"])
        self.assertTrue(quote["title"].startswith("«"))

        fragment = titles.fallback_long_bundle(dict(base_ctx, transcript=(
            "Также Рубио заявил, что им не нужно будет ничего никакого одобрения, "
            "чтобы разбомбить кубу и начать специальную военную операцию."
        )), pf)
        self.assertNotIn("Заявил, что им не нужно", fragment["title"])
        self.assertNotIn("американскиестребители", fragment["title"])

    def test_titles_reject_garbage_and_refine_reaction(self):
        from clipper import titles
        from clipper.profanity import ProfanityFilter

        pf = ProfanityFilter("")
        self.assertEqual(titles._meaningful_phrase("агатак", pf), "")
        self.assertEqual(titles._meaningful_phrase("Aborto", pf), "")
        self.assertEqual(titles._meaningful_phrase("SpeedLaugh", pf), "")
        ctx = {
            "channel_display": "Stintik", "channel": "stintik", "kind": "chat",
            "top_phrase": "агатак", "transcript": "", "original_title": "",
            "amount": "", "game": "",
        }
        bundle = titles.generate_bundle(ctx, {"llm_enabled": False}, pf)
        self.assertNotIn("агатак", bundle["title"])
        refined = titles.refine_reaction_title("Реакция на видео", {"title": "Смешные коты"}, "Stintik", pf)
        self.assertEqual(refined, "STINTIK СМОТРИТ: Смешные коты")


class DonationTests(unittest.TestCase):
    def test_is_donation(self):
        ok, amount = is_donation("streamelements", "user123 just tipped $5.00!")
        self.assertTrue(ok)
        self.assertIn("$5.00", amount)

        ok, amount = is_donation("vasya", "Задонатил 500 рублей на развитие канала")
        self.assertTrue(ok)
        self.assertIn("500", amount)

        ok, _ = is_donation("vasya", "донат на 1000")
        self.assertTrue(ok)

        ok, _ = is_donation("vasya", "спасибо за поддержку!")
        self.assertTrue(ok)

        ok, _ = is_donation("vasya", "у меня 100 рублей в кармане")
        self.assertFalse(ok)

    def test_merge_close_donations(self):
        msgs = [
            {"t": 100.0, "user": "donationalerts", "text": "Вася задонатил 500 ₽"},
            {"t": 102.0, "user": "donationalerts", "text": "Спасибо за поддержку!"},
            {"t": 300.0, "user": "petya", "text": "задонатил 100 рублей"},
        ]
        events = detect_donations(msgs)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["t"], 100.0)
        self.assertIn("500", events[0]["amount"])


class AnalyzerTests(unittest.TestCase):
    @staticmethod
    def make_messages():
        msgs = []
        # спокойный фон: 2 сообщения каждые 10 секунд
        for i in range(0, 600, 10):
            msgs.append({"t": float(i), "user": f"user{i % 7}", "text": "привет", "emotes": 0})
            msgs.append({"t": float(i + 4), "user": f"user{(i + 3) % 7}", "text": "норм", "emotes": 0})
        # всплеск активности на 19-й минуте (300–318 с)
        hype = ["АХАХАХА", "ору", "клип срочно", "ЖЕСТЬ", "ЧТО ЭТО БЫЛО", "топ"]
        for j in range(120):
            t = 300.0 + (j % 36) * 0.5
            msgs.append({
                "t": t,
                "user": f"viewer{j % 40}",
                "text": hype[j % len(hype)],
                "emotes": 1 if j % 3 == 0 else 0,
            })
        # донат ближе к концу
        msgs.append({"t": 520.0, "user": "donationalerts", "text": "Вася задонатил 500 ₽", "emotes": 0})
        msgs.append({"t": 521.0, "user": "donationalerts", "text": "Спасибо за поддержку!", "emotes": 0})
        msgs.sort(key=lambda m: m["t"])
        # numpy-подобный «emote only»: добавим чистые эмодзи-сообщения в пике
        for j in range(10):
            msgs.append({"t": 309.0 + j * 0.3, "user": f"emote{j}", "text": "", "emotes": 2})
        msgs.sort(key=lambda m: m["t"])
        return msgs

    def options(self, **overrides):
        base = {
            "clip_count": 3,
            "clip_min_sec": 25,
            "clip_max_sec": 40,
            "donation_mode": "cut",
            "donation_window_before": 4.0,
            "donation_window_after": 14.0,
        }
        base.update(overrides)
        return base

    def test_finds_hype_peak_cut_mode(self):
        result = analyze_chat(self.make_messages(), 600.0, self.options())
        moments = result["moments"]
        self.assertTrue(moments, result["warnings"])
        self.assertGreaterEqual(len(result["donations"]), 1)
        # лучший момент накрывает всплеск
        self.assertTrue(any(m["start"] <= 310 <= m["end"] for m in moments), moments)
        self.assertLessEqual(len(moments), 3)
        # в режиме «вырезать» окна не пересекаются с донатами
        for m in moments:
            for d in result["donations"]:
                self.assertFalse(m["start"] < d["t"] + 12 and m["end"] > d["t"] - 2, (m, d))
        self.assertTrue(all(m["reasons"] for m in moments))

    def test_keep_mode_includes_donation(self):
        result = analyze_chat(self.make_messages(), 600.0, self.options(donation_mode="keep"))
        moments = result["moments"]
        self.assertTrue(any(m["donations"] for m in moments), "донат должен попасть хотя бы в один момент")

    def test_separate_mode_creates_donation_clip(self):
        result = analyze_chat(self.make_messages(), 600.0, self.options(clip_count=4, donation_mode="separate"))
        kinds = [m["kind"] for m in result["moments"]]
        self.assertIn("donation", kinds)
        self.assertLessEqual(len(result["moments"]), 4)
        don_moment = next(m for m in result["moments"] if m["kind"] == "donation")
        self.assertTrue(any(d["t"] >= don_moment["start"] and d["t"] <= don_moment["end"] for d in result["donations"]))

    def test_empty_chat(self):
        result = analyze_chat([], 600.0, self.options())
        self.assertEqual(result["moments"], [])
        self.assertTrue(result["warnings"])

    def test_top_phrase(self):
        msgs = [{"t": 1, "user": "a", "text": "не шуми братан"}, {"t": 2, "user": "b", "text": "не шуми братан"},
                {"t": 3, "user": "c", "text": "!"}, {"t": 4, "user": "d", "text": "https://example.com"}]
        self.assertEqual(top_phrase(msgs), "не шуми братан")


class MontagePlanTests(unittest.TestCase):
    def test_cuts_pauses(self):
        words = [
            {"start": 0.5, "end": 1.0, "word": "привет"},
            {"start": 1.1, "end": 1.5, "word": "как"},
            {"start": 5.0, "end": 5.5, "word": "дела"},
            {"start": 5.6, "end": 6.0, "word": "друзья"},
        ]
        keep = editor.build_keep_ranges(8.0, words, cut_pauses=True, pause_min=1.5, min_total=3.0)
        self.assertGreaterEqual(len(keep), 2)
        self.assertFalse(any(s <= 3.0 <= e for s, e in keep), keep)
        self.assertTrue(any(s <= 0.6 <= e for s, e in keep), keep)
        self.assertTrue(any(s <= 5.4 <= e for s, e in keep), keep)

    def test_remove_ranges(self):
        keep = editor.build_keep_ranges(
            30.0, [], cut_pauses=False, remove_ranges=[(10.0, 16.0)], min_total=5.0,
        )
        self.assertEqual(keep, [(0.0, 10.0), (16.0, 30.0)])

    def test_fallback_when_too_short(self):
        words = [{"start": 0.5, "end": 0.7, "word": "да"}]
        keep = editor.build_keep_ranges(30.0, words, cut_pauses=True, pause_min=1.5, min_total=6.0)
        self.assertEqual(keep, [(0.0, 30.0)])

    def test_remap_intervals(self):
        keep = [(10.0, 12.0), (20.0, 23.0)]
        mapped = audio_censor.remap_intervals([(10.5, 11.0), (21.0, 21.5), (5.0, 6.0)], keep)
        self.assertEqual(mapped, [(0.5, 1.0), (3.0, 3.5)])

    def test_enable_expr(self):
        expr = audio_censor.build_enable_expr([(0.5, 1.0), (2.0, 2.5)])
        self.assertEqual(expr, "between(t,0.500,1.000)+between(t,2.000,2.500)")


class SubtitlesTests(unittest.TestCase):
    def test_remap_words_with_cut(self):
        from clipper.subtitles import remap_words

        words = [
            {"start": 0.0, "end": 0.5, "word": "привет"},
            {"start": 5.0, "end": 5.4, "word": "дела"},
            {"start": 9.0, "end": 9.4, "word": "вырезано"},
        ]
        mapped = remap_words(words, [(0.0, 1.0), (4.5, 6.0)])
        self.assertEqual(len(mapped), 2)
        self.assertAlmostEqual(mapped[1]["start"], 1.5, places=2)
        self.assertAlmostEqual(mapped[1]["end"], 1.9, places=2)

    def test_cues_and_ass_calm_style(self):
        from clipper import subtitles

        pf = ProfanityFilter("")
        words = [
            {"start": 0.0, "end": 0.3, "word": "Я"},
            {"start": 0.3, "end": 0.6, "word": "не"},
            {"start": 0.6, "end": 1.0, "word": "могу"},
            {"start": 1.0, "end": 1.4, "word": "блять!"},
            {"start": 6.0, "end": 6.3, "word": "стоп"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            res = subtitles.write_subtitle_file(
                Path(tmp) / "subs.ass", words, [(0.0, 8.0)],
                pf=pf, mask=True, width=1080, height=1920, font="Segoe UI", vertical=True,
            )
            self.assertIsNotNone(res)
            self.assertEqual(res["cues"], 2)  # пауза больше секунды разрывает реплику
            content = Path(res["path"]).read_text(encoding="utf-8")
            self.assertIn("Style: Calm,Segoe UI,56,", content)
            self.assertIn("PlayResX: 1080", content)
            self.assertIn("PlayResY: 1920", content)
            self.assertIn("Dialogue: 0,", content)
            self.assertIn("б****!", content)
            self.assertNotIn("блять", content)
            self.assertIn("\\fad(140,140)", content)
            self.assertNotIn("\\k", content)  # без караоке-анимаций

    def test_noise_filtered(self):
        from clipper.subtitles import clean_word

        self.assertEqual(clean_word("[Музыка]"), "")
        self.assertEqual(clean_word("♪"), "")
        self.assertEqual(clean_word("привет,"), "привет,")


class BeepTests(unittest.TestCase):
    def test_generate_beep_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "beep.wav"
            audio_censor.generate_beep_wav(path, 2.0, [(0.5, 1.0)])
            with wave.open(str(path), "rb") as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 48000)
                self.assertEqual(wf.getnframes(), 96000)
                frames = array.array("h")
                frames.frombytes(wf.readframes(wf.getnframes()))
            # до интервала — тишина, внутри — сигнал
            self.assertTrue(all(v == 0 for v in frames[: 48000 // 2]))
            mid = frames[int(0.65 * 48000): int(0.85 * 48000)]
            self.assertGreater(max(abs(v) for v in mid), 3000)


class TitlesTests(unittest.TestCase):
    def setUp(self):
        self.pf = ProfanityFilter("")
        self.context = {
            "channel": "stintik", "channel_display": "Stintik", "game": "Just Chatting",
            "kind": "chat", "reasons": ["всплеск чата ×3"], "top_phrase": "не шуми братан",
            "chat_samples": [], "transcript": "текст", "original_title": "",
            "amount": "", "vod_time": "0:10:00–0:10:40", "source_url": "",
        }

    def test_fallback_masks_profanity(self):
        ctx = dict(self.context, top_phrase="блять как же это круто")
        settings = {"llm_enabled": False}
        bundle = titles.generate_bundle(ctx, settings, self.pf)
        self.assertEqual(bundle["source"], "fallback")
        self.assertIn("Stintik", bundle["title"])
        self.assertFalse(self.pf.contains(bundle["title"]), bundle["title"])
        self.assertTrue(bundle["hashtags"])

    def test_fallback_donation(self):
        ctx = dict(self.context, kind="donation", amount="500 ₽")
        bundle = titles.generate_bundle(ctx, {"llm_enabled": False}, self.pf)
        self.assertIn("ДОНАТ", bundle["title"])
        self.assertIn("500 ₽", bundle["title"])

    def test_quoted_title_keeps_guillemets(self):
        bundle = titles.generate_bundle(dict(self.context), {"llm_enabled": False}, self.pf)
        self.assertEqual(bundle["title"], "«не шуми братан» — Stintik")

    def test_sanitize_title_strips_outer_quotes_only(self):
        self.assertEqual(titles.sanitize_title('"Просто заголовок"', self.pf), "Просто заголовок")
        self.assertEqual(titles.sanitize_title("«Просто заголовок»", self.pf), "Просто заголовок")
        self.assertEqual(titles.sanitize_title("«цитата» — канал", self.pf), "«цитата» — канал")

    def test_unique_titles(self):
        used = set()
        first = titles.ensure_unique_title("Одинаковый заголовок", used)
        second = titles.ensure_unique_title("Одинаковый заголовок", used)
        self.assertEqual(first, "Одинаковый заголовок")
        self.assertEqual(second, "Одинаковый заголовок #2")

    @mock.patch("clipper.titles.requests.post")
    def test_llm_json_and_masking(self, mock_post):
        class FakeResp:
            status_code = 200
            text = ""

            def json(self):
                return {"choices": [{"message": {"content": "```json\n{\"title\": \"БЛЯТЬ ВОТ ЭТО ПОВОРОТ\", \"description\": \"Описание с хуйней\", \"hashtags\": [\"#twitch\", \"#тест\"]}\n```"}}]}

        mock_post.return_value = FakeResp()
        settings = {
            "llm_enabled": True, "llm_base_url": "https://api.example.com/v1",
            "llm_api_key": "test-key", "llm_model": "test-model",
        }
        bundle = titles.generate_bundle(self.context, settings, self.pf)
        self.assertEqual(bundle["source"], "llm")
        self.assertFalse(self.pf.contains(bundle["title"]), bundle["title"])
        self.assertFalse(self.pf.contains(bundle["description"]), bundle["description"])
        self.assertIn("#тест", bundle["hashtags"])
        mock_post.assert_called_once()

    @mock.patch("clipper.titles.requests.post", side_effect=OSError("network down"))
    def test_llm_error_falls_back(self, _mock_post):
        settings = {
            "llm_enabled": True, "llm_base_url": "https://api.example.com/v1",
            "llm_api_key": "test-key", "llm_model": "test-model",
        }
        bundle = titles.generate_bundle(self.context, settings, self.pf)
        self.assertEqual(bundle["source"], "fallback")
        self.assertIn("Stintik", bundle["title"])


class ParsingTests(unittest.TestCase):
    def test_detect_input(self):
        self.assertEqual(detect_input("https://www.twitch.tv/videos/2971096370")["type"], "vod")
        self.assertEqual(detect_input("https://www.twitch.tv/videos/2971096370")["video_id"], "2971096370")
        clip = detect_input("https://clips.twitch.tv/SuaveTolerantGoshawkWutFace-bML_b4ULzhOPaZ-J")
        self.assertEqual(clip["type"], "clip")
        self.assertEqual(clip["slug"], "SuaveTolerantGoshawkWutFace-bML_b4ULzhOPaZ-J")
        clip2 = detect_input("https://www.twitch.tv/stintik/clip/SomeSlug_abc-123")
        self.assertEqual(clip2["type"], "clip")
        self.assertEqual(detect_input("stintik")["login"], "stintik")
        self.assertEqual(detect_input("https://www.twitch.tv/stintik")["type"], "channel")
        self.assertEqual(detect_input("https://www.twitch.tv/directory")["type"], "unknown")

    def test_helpers(self):
        self.assertEqual(parse_vod_id("2971096370"), "2971096370")
        self.assertEqual(parse_clip_slug("https://clips.twitch.tv/AbCdEf-12345"), "AbCdEf-12345")
        self.assertEqual(normalize_login("@Stintik"), "stintik")
        self.assertEqual(normalize_login("https://twitch.tv/stintik/videos"), "stintik")


class LongModeTests(unittest.TestCase):
    @staticmethod
    def sample_messages():
        msgs = []
        for i in range(0, 1200, 10):
            msgs.append({"t": float(i), "user": f"u{i % 5}", "text": "норм", "emotes": 0})
        for j in range(180):
            msgs.append({"t": 300.0 + j * 1.0, "user": f"v{j % 60}", "text": "интересно", "emotes": 0})
            msgs.append({"t": 300.5 + j * 1.0, "user": f"w{j % 60}", "text": "ахах", "emotes": 0})
        msgs.sort(key=lambda m: m["t"])
        return msgs

    def test_find_long_windows(self):
        from clipper.chat_analyzer import find_long_windows

        res = find_long_windows(
            self.sample_messages(), 1200.0,
            {"long_minutes": 8, "clip_count": 2, "donation_mode": "keep"},
        )
        moments = res["moments"]
        self.assertGreaterEqual(len(moments), 1)
        self.assertLessEqual(len(moments), 2)
        for m in moments:
            self.assertAlmostEqual(m["end"] - m["start"], 480.0, delta=1.0)
            self.assertEqual(m["kind"], "long")
            self.assertTrue(m["reasons"])
        top = max(moments, key=lambda m: m["score"])
        self.assertLessEqual(top["start"], 320.0)
        self.assertGreaterEqual(top["end"], 460.0)

    def test_find_long_windows_empty(self):
        from clipper.chat_analyzer import find_long_windows

        res = find_long_windows([], 600.0, {"long_minutes": 3})
        self.assertEqual(res["moments"], [])
        self.assertTrue(res["warnings"])

    def test_find_long_windows_auto_long(self):
        from clipper.chat_analyzer import find_long_windows

        # 40 минут ровного активного чата, затем 20 минут тишины
        msgs = [
            {"t": float(i), "user": f"u{i % 40}", "text": "обсуждаем", "emotes": 0}
            for i in range(0, 2400, 5)
        ]
        res = find_long_windows(
            msgs, 3600.0,
            {"long_minutes": 0, "clip_count": 1, "donation_mode": "keep"},
        )
        self.assertTrue(res["stats"]["auto"])
        self.assertGreaterEqual(res["stats"]["target_minutes"], 20.0)
        moments = res["moments"]
        self.assertTrue(moments)
        self.assertAlmostEqual(moments[0]["end"] - moments[0]["start"], 2400.0, delta=60.0)

    def test_find_long_windows_auto_short_burst(self):
        from clipper.chat_analyzer import find_long_windows

        # короткий 4-минутный всплеск среди часа тишины не растягивается
        msgs = [
            {"t": 300.0 + i, "user": f"v{i % 30}", "text": "ахах", "emotes": 0}
            for i in range(0, 240, 2)
        ]
        res = find_long_windows(
            msgs, 3600.0,
            {"long_minutes": 0, "clip_count": 1, "donation_mode": "keep"},
        )
        self.assertTrue(res["stats"]["auto"])
        self.assertGreaterEqual(res["stats"]["target_seconds"], 8 * 60)
        self.assertLessEqual(res["stats"]["target_seconds"], 12 * 60)
        self.assertTrue(res["moments"])

    def test_find_long_windows_min_8_minutes(self):
        from clipper.chat_analyzer import find_long_windows

        msgs = [
            {"t": float(i), "user": f"u{i % 10}", "text": "норм", "emotes": 0}
            for i in range(0, 1200, 10)
        ]
        res = find_long_windows(
            msgs, 1200.0,
            {"long_minutes": 3, "long_count": 1, "donation_mode": "keep"},
        )
        self.assertEqual(res["stats"]["target_seconds"], 480.0)
        self.assertTrue(res["moments"])

    def test_find_long_windows_manual_over_20_min(self):
        from clipper.chat_analyzer import find_long_windows

        msgs = [
            {"t": float(i), "user": f"u{i % 30}", "text": "история", "emotes": 0}
            for i in range(0, 2400, 6)
        ]
        res = find_long_windows(
            msgs, 3600.0,
            {"long_minutes": 25, "clip_count": 1, "donation_mode": "keep"},
        )
        self.assertFalse(res["stats"]["auto"])
        self.assertEqual(res["stats"]["target_seconds"], 1500.0)
        self.assertTrue(res["moments"])
        self.assertAlmostEqual(res["moments"][0]["end"] - res["moments"][0]["start"], 1500.0, delta=1.0)

    @staticmethod
    def two_burst_messages():
        msgs = []
        for base_t in (600.0, 3600.0):
            for i in range(0, 600):
                msgs.append({"t": base_t + i, "user": f"u{i % 30}", "text": "обсуждаем", "emotes": 0})
        msgs.sort(key=lambda m: m["t"])
        return msgs

    def test_find_long_windows_auto_count_multiple(self):
        from clipper.chat_analyzer import find_long_windows

        res = find_long_windows(
            self.two_burst_messages(), 7200.0,
            {"long_minutes": 8, "long_count": 0, "clip_count": 5, "donation_mode": "keep"},
        )
        self.assertTrue(res["stats"]["auto_count"])
        self.assertEqual(len(res["moments"]), 2)
        starts = sorted(m["start"] for m in res["moments"])
        self.assertLess(starts[0], 1200.0)
        self.assertGreater(starts[1], 3000.0)

    def test_find_long_windows_auto_count_single(self):
        from clipper.chat_analyzer import find_long_windows

        msgs = [
            {"t": 300.0 + i, "user": f"u{i % 20}", "text": "история", "emotes": 0}
            for i in range(0, 480)
        ]
        res = find_long_windows(
            msgs, 7200.0,
            {"long_minutes": 8, "long_count": 0, "clip_count": 5, "donation_mode": "keep"},
        )
        self.assertTrue(res["stats"]["auto_count"])
        self.assertEqual(len(res["moments"]), 1)

    def test_find_long_windows_manual_long_count(self):
        from clipper.chat_analyzer import find_long_windows

        res = find_long_windows(
            self.two_burst_messages(), 7200.0,
            {"long_minutes": 8, "long_count": 1, "donation_mode": "keep"},
        )
        self.assertFalse(res["stats"]["auto_count"])
        self.assertEqual(res["stats"]["requested_count"], 1)
        self.assertEqual(len(res["moments"]), 1)

    @staticmethod
    def ctx(**over):
        ctx = {
            "channel": "stintik", "channel_display": "Stintik", "game": "Just Chatting",
            "kind": "long", "reasons": ["устойчивая активность чата"],
            "top_phrase": "", "chat_samples": [], "transcript": "",
            "original_title": "", "duration_minutes": 8.0, "words_count": 1100, "wpm": 130,
            "chat_msgs": 900, "chat_users": 120, "source_url": "",
        }
        ctx.update(over)
        return ctx

    def test_long_fallback_story(self):
        ctx = self.ctx(transcript="Короче, слушайте историю. Однажды я пошёл в магазин и забыл кошелёк. Было смешно. " * 3)
        pf = ProfanityFilter("")
        bundle = titles.generate_long_bundle(ctx, {"llm_enabled": False}, pf)
        self.assertEqual(bundle["source"], "fallback")
        self.assertEqual(bundle["long_kind"], "story")
        self.assertIn("магазин", bundle["title"])
        self.assertNotIn("Короче", bundle["title"])
        self.assertTrue(bundle["topic"])
        self.assertIn("Stintik", bundle["description"])
        self.assertIn("#истории", bundle["hashtags"])

    def test_long_fallback_reaction(self):
        ctx = self.ctx(
            transcript="Сейчас смотрим видео, включаю ролик. Гляньте, что будет. " * 3,
            wpm=70, top_phrase="не шуми братан",
        )
        pf = ProfanityFilter("")
        bundle = titles.generate_long_bundle(ctx, {"llm_enabled": False}, pf)
        self.assertEqual(bundle["long_kind"], "reaction")
        self.assertIn("не шуми братан", bundle["title"])
        self.assertFalse(pf.contains(bundle["title"]))

    @mock.patch("clipper.titles.requests.post")
    def test_long_llm_parse(self, mock_post):
        class FakeResp:
            status_code = 200
            text = ""

            def json(self):
                return {"choices": [{"message": {"content": (
                    '{"kind": "reaction", "topic": "смешные видео с котами", '
                    '"title": "Смотрим смешные видео с котами | Stintik", '
                    '"description": "Описание", "hashtags": ["#twitch", "#реакция"], '
                    '"source_query": "смешные коты подборка"}'
                )}}]}

        mock_post.return_value = FakeResp()
        ctx = self.ctx(transcript="смотрим видео")
        settings = {
            "llm_enabled": True, "llm_base_url": "https://api.example.com/v1",
            "llm_api_key": "k", "llm_model": "m",
        }
        bundle = titles.generate_long_bundle(ctx, settings, ProfanityFilter(""))
        self.assertEqual(bundle["source"], "llm")
        self.assertEqual(bundle["long_kind"], "reaction")
        self.assertEqual(bundle["topic"], "смешные видео с котами")
        self.assertIn("Смотрим смешные видео", bundle["title"])
        self.assertEqual(bundle["source_query"], "смешные коты подборка")
        mock_post.assert_called_once()


class DonationSmartCutTests(unittest.TestCase):
    def test_classify_donations_interesting(self):
        from clipper.chat_analyzer import classify_donations

        msgs = []
        for i in range(0, 600, 5):
            msgs.append({"t": float(i), "user": f"u{i % 9}", "text": "норм", "emotes": 0})
        for j in range(40):
            msgs.append({
                "t": 300.0 + j * 0.5,
                "user": f"r{j % 15}",
                "text": "АХАХАХА" if j % 2 else "ЖЕСТЬ",
                "emotes": 1 if j % 3 == 0 else 0,
            })
        msgs.sort(key=lambda m: m["t"])
        events = [
            {"t": 300.0, "user": "donationalerts", "text": "Вася задонатил 1000 ₽", "amount": "1000 ₽"},
            {"t": 120.0, "user": "donationalerts", "text": "Петя задонатил 50 ₽", "amount": "50 ₽"},
        ]
        out = classify_donations(events, msgs)
        by_t = {d["t"]: d for d in out}
        self.assertTrue(by_t[300.0]["interesting"])
        self.assertFalse(by_t[120.0]["interesting"])
        self.assertEqual(by_t[300.0]["amount_value"], 1000.0)

    def test_plan_cuts_donation_and_answer(self):
        from clipper.pipeline import _plan_donation_cuts

        words = [
            {"start": 6.0 + i * 0.8, "end": 6.7 + i * 0.8, "word": f"слово{i}"}
            for i in range(20)
        ]
        cuts, notes, stats = _plan_donation_cuts(
            words, [{"t": 5.0, "interesting": False, "amount": "500 ₽"}], 60.0,
            keep_interesting=True,
        )
        self.assertEqual(stats["cut"], 1)
        self.assertEqual(stats["kept"], 0)
        self.assertEqual(len(cuts), 1)
        s, e = cuts[0]
        self.assertLessEqual(s, 3.1)                        # начинает с окна доната
        self.assertGreaterEqual(e, 6.0 + 19 * 0.8 + 0.7)    # захватывает весь ответ стримера
        self.assertTrue(any("ответом" in n for n in notes))

        # нет слов (STT недоступен) — обычное фиксированное окно
        cuts0, _, st0 = _plan_donation_cuts([], [{"t": 5.0, "interesting": False}], 60.0)
        self.assertEqual(cuts0, [(3.0, 17.0)])
        self.assertEqual(st0["cut"], 1)

    def test_plan_keeps_interesting_with_good_answer(self):
        from clipper.pipeline import _plan_donation_cuts

        words = [
            {"start": 6.0 + i * 0.8, "end": 6.7 + i * 0.8, "word": "слово"}
            for i in range(20)
        ]
        cuts, notes, stats = _plan_donation_cuts(
            words, [{"t": 5.0, "interesting": True, "amount": "5000 ₽"}], 60.0,
            keep_interesting=True,
        )
        self.assertEqual(cuts, [])
        self.assertEqual(stats["kept"], 1)
        self.assertEqual(stats["cut"], 0)
        self.assertTrue(any("оставляю" in n for n in notes))

        # одно слово «спасибо» — это не содержательный ответ: вырезаем
        cuts2, _, st2 = _plan_donation_cuts(
            [{"start": 5.2, "end": 5.6, "word": "спасибо"}],
            [{"t": 5.0, "interesting": True}], 60.0, keep_interesting=True,
        )
        self.assertEqual(st2["kept"], 0)
        self.assertEqual(st2["cut"], 1)
        self.assertGreaterEqual(cuts2[0][1], 17.0)

        # если умное оставление выключено — вырезаем даже интересный
        cuts3, _, st3 = _plan_donation_cuts(
            words, [{"t": 5.0, "interesting": True}], 60.0, keep_interesting=False,
        )
        self.assertEqual(st3["kept"], 0)
        self.assertEqual(st3["cut"], 1)

    def test_analyze_chat_cut_keeps_interesting_donation_window(self):
        """В режиме cut+keep_interesting супер-интересный донат может попасть в клипы."""
        from clipper.chat_analyzer import analyze_chat

        msgs = []
        for i in range(0, 600, 4):
            msgs.append({"t": float(i), "user": f"u{i % 9}", "text": "норм", "emotes": 0})
        # супер-интересный донат в 300 с + бурная реакция чата
        msgs.append({"t": 300.0, "user": "donationalerts", "text": "Вася задонатил 5000 ₽", "emotes": 0})
        for j in range(60):
            msgs.append({
                "t": 300.0 + j * 0.4, "user": f"r{j % 25}",
                "text": "АХАХАХА" if j % 2 else "ЖЕСТЬ", "emotes": 1 if j % 3 == 0 else 0,
            })
        # обычный скучный донат в 500 с
        msgs.append({"t": 500.0, "user": "donationalerts", "text": "Петя задонатил 50 ₽", "emotes": 0})
        msgs.sort(key=lambda m: m["t"])
        opts = {
            "clip_count": 3, "clip_min_sec": 25, "clip_max_sec": 40,
            "donation_mode": "cut", "keep_interesting": True,
        }
        res = analyze_chat(msgs, 600.0, opts)
        donations = res["donations"]
        by_t = {d["t"]: d for d in donations}
        self.assertTrue(by_t[300.0]["interesting"])
        self.assertFalse(by_t[500.0]["interesting"])
        # окно с интересным донатом выбирается как момент (с бонусом)
        self.assertTrue(any(m["start"] <= 305 <= m["end"] for m in res["moments"]), res["moments"])
        # а скучный донат по-прежнему не попадает в окна
        for m in res["moments"]:
            self.assertFalse(m["start"] < 512 and m["end"] > 498, m)


class SettingsTests(unittest.TestCase):
    def test_normalize_settings(self):
        from clipper.config import normalize_settings

        s = normalize_settings({
            "clip_count": "999", "clip_min_sec": 30, "clip_max_sec": 20,
            "format": "VERTICAL", "donation_mode": "bad", "censor_enabled": "false",
            "analysis_hours": "100", "max_height": 5000,
        })
        self.assertEqual(s["clip_count"], 12)
        self.assertGreaterEqual(s["clip_max_sec"], s["clip_min_sec"] + 5)
        self.assertEqual(s["format"], "vertical")
        self.assertEqual(s["donation_mode"], "cut")
        self.assertFalse(s["censor_enabled"])
        self.assertEqual(s["analysis_hours"], 48.0)
        self.assertEqual(s["max_height"], 2160)

        s2 = normalize_settings({
            "stt_device": "GPU", "encoder": "что-то", "subtitles_enabled": "false",
            "long_minutes": "100", "subtitles_font": " Calibri ",
        })
        self.assertEqual(s2["stt_device"], "gpu")
        self.assertEqual(s2["encoder"], "auto")
        self.assertFalse(s2["subtitles_enabled"])
        self.assertEqual(s2["long_minutes"], 90)
        self.assertEqual(s2["subtitles_font"], "Calibri")

        # значения по умолчанию: тишина, авто-длительность и авто-количество
        default = normalize_settings({})
        self.assertEqual(default["censor_mode"], "mute")
        self.assertEqual(default["long_minutes"], 0)
        self.assertEqual(default["long_count"], 0)
        self.assertEqual(normalize_settings({"long_minutes": 0})["long_minutes"], 0)
        self.assertEqual(normalize_settings({"long_minutes": 3})["long_minutes"], 8)
        self.assertEqual(normalize_settings({"censor_mode": "beep"})["censor_mode"], "beep")
        self.assertEqual(normalize_settings({"long_count": 3})["long_count"], 3)
        self.assertEqual(normalize_settings({"long_count": "100"})["long_count"], 12)
        # новые стили субтитров и экспериментальный авто-зум
        self.assertEqual(default["shorts_subtitles_style"], "pop")
        self.assertFalse(default["reaction_zoom"])
        self.assertEqual(
            normalize_settings({"subtitles_style": "pop", "shorts_subtitles_style": "calm"})["subtitles_style"],
            "pop",
        )
        self.assertEqual(
            normalize_settings({"shorts_subtitles_style": "calm"})["shorts_subtitles_style"],
            "calm",
        )
        self.assertTrue(normalize_settings({"reaction_zoom": "true"})["reaction_zoom"])
        self.assertEqual(normalize_settings({"shorts_subtitles_style": "bad"})["shorts_subtitles_style"], "pop")


class VodSelectionTests(unittest.TestCase):
    def test_api_vods_lists_channel_vods(self):
        import app as app_module

        fake = mock.MagicMock()
        fake.get_videos.return_value = [
            {
                "id": "2971096370", "title": "конторский агент", "length_seconds": 15225,
                "created_at": "2026-12-26T18:00:00Z", "game": "Just Chatting",
            },
            {
                "id": "2970000001", "title": "вчерашний стрим", "length_seconds": 7200,
                "created_at": "2026-12-25T18:00:00Z", "game": "Dota 2",
            },
        ]
        with mock.patch.object(app_module, "TwitchGQL") as gql_cls:
            gql_cls.return_value = fake
            client = app_module.app.test_client()
            resp = client.get("/api/vods?channel=@Stintik")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["channel"], "stintik")
        self.assertEqual([it["id"] for it in data["items"]], ["2971096370", "2970000001"])
        self.assertEqual(data["items"][0]["url"], "https://www.twitch.tv/videos/2971096370")
        fake.get_videos.assert_called_once_with("stintik", first=20)

    def test_api_vods_rejects_empty_channel(self):
        import app as app_module

        client = app_module.app.test_client()
        resp = client.get("/api/vods?channel=")
        self.assertEqual(resp.status_code, 400)

    def test_job_rejects_bad_vod_id(self):
        import app as app_module

        client = app_module.app.test_client()
        resp = client.post("/api/jobs", json={"mode": "vod", "channel": "stintik", "video_id": "abc"})
        self.assertEqual(resp.status_code, 400)

    def test_pipeline_run_passes_video_id(self):
        from clipper import pipeline

        with mock.patch.object(pipeline, "TwitchGQL"), \
                mock.patch.object(pipeline, "ffmpeg_exe", return_value="ffmpeg"), \
                mock.patch.object(pipeline, "ffprobe_exe", return_value="ffprobe"), \
                mock.patch.object(pipeline, "_run_vod", return_value=[]) as run_vod, \
                mock.patch.object(pipeline, "_run_long", return_value=[]) as run_long:
            pipeline.run(
                object(), {"mode": "vod", "channel": "stintik", "video_id": "2971096370"}, {},
            )
            pipeline.run(
                object(), {"mode": "long", "channel": "stintik", "video_id": "2971096370"}, {},
            )
        self.assertEqual(run_vod.call_args.kwargs.get("video_id"), "2971096370")
        self.assertEqual(run_long.call_args.kwargs.get("video_id"), "2971096370")


class LongTrimTests(unittest.TestCase):
    def test_trim_long_keep_edges(self):
        from clipper import pipeline

        words = [
            {"word": "привет", "start": 25.0, "end": 25.4},
            {"word": "пока", "start": 560.0, "end": 560.5},
        ]
        kept, info = pipeline._trim_long_keep([(0.0, 570.0)], words, 570.0)
        self.assertAlmostEqual(kept[0][0], 24.5, delta=0.1)
        self.assertAlmostEqual(kept[0][1], 561.7, delta=0.1)
        self.assertGreater(info["start_trim"], 20.0)
        self.assertGreater(info["end_trim"], 8.0)

    def test_trim_long_keep_respects_min_8_minutes(self):
        from clipper import pipeline

        words = [
            {"word": "старт", "start": 40.0, "end": 40.3},
            {"word": "конец", "start": 470.0, "end": 470.3},
        ]
        kept, info = pipeline._trim_long_keep([(0.0, 480.0)], words, 480.0)
        self.assertAlmostEqual(kept[0][0], 0.0, delta=0.1)
        self.assertAlmostEqual(kept[0][1], 480.0, delta=0.1)
        self.assertGreaterEqual(kept[0][1] - kept[0][0], 479.9)

    def test_trim_long_keep_no_words(self):
        from clipper import pipeline

        kept, info = pipeline._trim_long_keep([(0.0, 600.0)], [], 600.0)
        self.assertEqual(kept, [(0.0, 600.0)])
        self.assertEqual(info["start_trim"], 0.0)


class ThumbnailStyleTests(unittest.TestCase):
    def test_clean_title_and_duration(self):
        from clipper import thumbnails

        self.assertEqual(
            thumbnails._clean_thumb_title("«ЗАЙДИ В ДОМ» — Stintik", "Stintik"),
            "ЗАЙДИ В ДОМ",
        )
        self.assertEqual(
            thumbnails._clean_thumb_title("Тема — Stintik", "Stintik"), "Тема",
        )
        self.assertEqual(thumbnails._format_duration(125.4, 2.09), "2:05")
        self.assertEqual(thumbnails._format_duration(0, 8), "8 мин")
        self.assertEqual(thumbnails._format_duration(3725), "1:02:05")

    def test_chat_side_detection_and_crop(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow не установлен")
        from clipper import thumbnails

        img = Image.new("RGB", (1280, 720), (30, 60, 90))
        draw = ImageDraw.Draw(img)
        # имитация колонки чата справа: множество мелких контрастных строк
        for row in range(60):
            for col in range(8):
                x0 = 1104 + col * 20
                y0 = 8 + row * 11
                draw.rectangle(
                    [x0, y0, x0 + 12, y0 + 5],
                    fill=(250, 250, 250) if (row + col) % 2 == 0 else (15, 15, 15),
                )
        self.assertEqual(thumbnails._detect_chat_side(img), "right")
        prepared = thumbnails._prepare_frame(img, "right")
        self.assertEqual(prepared.size, (1280, 720))
        no_chat = thumbnails._prepare_frame(img, None)
        self.assertEqual(no_chat.size, (1280, 720))

        # широкая левая панель чата (~35% ширины) должна определяться и срезаться
        wide = Image.new("RGB", (1280, 720), (18, 24, 44))
        wd = ImageDraw.Draw(wide)
        for row in range(60):
            for col in range(16):
                x0 = 4 + col * 27
                y0 = 8 + row * 11
                wd.rectangle([x0, y0, x0 + 18, y0 + 5], fill=(240, 240, 240) if (row + col) % 2 else (15, 15, 15))
        region = thumbnails._detect_chat_region(wide)
        self.assertIsNotNone(region)
        self.assertEqual(region[0], "left")
        self.assertGreaterEqual(region[1], 0.30)
        self.assertEqual(thumbnails._prepare_frame(wide, region).size, (1280, 720))

    def test_streamer_sticker_from_cutout(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow не установлен")
        from clipper import thumbnails

        cut = Image.new("RGBA", (80, 120), (0, 0, 0, 0))
        ImageDraw.Draw(cut).ellipse([12, 10, 68, 110], fill=(210, 160, 130, 255))
        sticker = thumbnails._make_streamer_sticker(cut)
        self.assertEqual(sticker.mode, "RGBA")
        self.assertGreater(sticker.width, 80)
        self.assertGreater(sticker.height, 120)

    def test_alert_banner_trim_and_cover_headline(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow не установлен")
        from clipper import thumbnails

        crop = Image.new("RGB", (220, 260), (40, 90, 60))
        d = ImageDraw.Draw(crop)
        d.rectangle([0, 0, 220, 20], fill=(15, 20, 35))
        d.rectangle([20, 6, 36, 12], fill=(250, 250, 250))
        d.rectangle([42, 6, 58, 12], fill=(250, 250, 250))
        d.rectangle([64, 6, 82, 12], fill=(250, 250, 250))
        d.rectangle([0, 225, 220, 260], fill=(15, 20, 35))
        d.rectangle([30, 236, 46, 244], fill=(250, 250, 250))
        d.rectangle([52, 236, 70, 244], fill=(250, 250, 250))
        d.rectangle([76, 236, 92, 244], fill=(250, 250, 250))
        trimmed, dx0, dy0, dx1, dy1 = thumbnails._trim_alert_banners(crop)
        self.assertEqual(dx0, 0)
        self.assertEqual(dx1, 0)
        self.assertGreater(dy0, 15)
        self.assertGreater(dy1, 25)
        self.assertLess(trimmed.height, crop.height - 35)

        self.assertEqual(
            thumbnails._cover_headline("У нас есть шанс освободить Кубу, заявил Трамп | lagoda1337", "lagoda1337"),
            "У нас есть шанс освободить Кубу, заявил Трамп",
        )
        self.assertEqual(
            thumbnails._cover_headline("«Расскажи-ка, откуда у тебя эти деньги» — lagoda1337", "lagoda1337"),
            "Расскажи-ка, откуда у тебя эти деньги",
        )


class YouTubeSourceTests(unittest.TestCase):
    def test_extract_video_ids(self):
        from clipper import youtube_source

        text = (
            "смотри https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10 и "
            "ещё youtu.be/9bZkp7q19f0, а также youtube.com/shorts/aBcDeFgHiJk?feature=share"
        )
        self.assertEqual(
            youtube_source.extract_video_ids(text),
            ["dQw4w9WgXcQ", "9bZkp7q19f0", "aBcDeFgHiJk"],
        )

    def test_scan_chat_links_priority(self):
        from clipper import youtube_source

        msgs = [
            {"t": 100.0, "user": "u1", "text": "https://youtu.be/dQw4w9WgXcQ"},
            {"t": 110.0, "user": "u2", "text": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            {"t": 120.0, "user": "u3", "text": "https://youtu.be/9bZkp7q19f0"},
            {"t": 5000.0, "user": "u4", "text": "https://youtu.be/aBcDeFgHiJk"},
        ]
        links = youtube_source.scan_chat_youtube_links(msgs, 0.0, 600.0)
        self.assertEqual([x["video_id"] for x in links], ["dQw4w9WgXcQ", "9bZkp7q19f0"])
        self.assertEqual(links[0]["count"], 2)
        self.assertEqual(links[0]["users"], ["u1", "u2"])

    def test_find_source_video_from_chat_link(self):
        from clipper import youtube_source

        called = {"search": False}

        def no_search(query, limit):
            called["search"] = True
            return []

        src = youtube_source.find_source_video(
            transcript="смотрим видео",
            bundle={"long_kind": "reaction"},
            ctx={"youtube_links": [{
                "video_id": "dQw4w9WgXcQ",
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "count": 2,
            }]},
            search_fn=no_search,
            oembed_fn=lambda url: {"title": "Оригинал", "channel": "Автор"},
        )
        self.assertIsNotNone(src)
        self.assertEqual(src["found_by"], "link")
        self.assertEqual(src["url"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(src["title"], "Оригинал")
        self.assertEqual(src["channel"], "Автор")
        self.assertFalse(called["search"])

    def test_find_source_video_reaction_search(self):
        from clipper import youtube_source

        results = [
            {
                "video_id": "AAAAAAAAAAA", "title": "РЕАКЦИЯ на смешных котов",
                "channel": "Stintik", "url": "https://www.youtube.com/watch?v=AAAAAAAAAAA",
            },
            {
                "video_id": "BBBBBBBBBBB", "title": "Смешные коты подборка",
                "channel": "Cats Channel", "url": "https://www.youtube.com/watch?v=BBBBBBBBBBB",
            },
        ]
        src = youtube_source.find_source_video(
            transcript="Сейчас смотрим видео. Гляньте, что будет.",
            bundle={
                "long_kind": "reaction", "topic": "смешные видео с котами",
                "title": "Реакция на видео: смешные коты", "source_query": "",
            },
            ctx={"channel_display": "Stintik"},
            search_fn=lambda q, l: results,
            oembed_fn=lambda url: {},
        )
        self.assertIsNotNone(src)
        self.assertEqual(src["found_by"], "search")
        self.assertEqual(src["video_id"], "BBBBBBBBBBB")
        self.assertEqual(src["title"], "Смешные коты подборка")
        self.assertEqual(src["channel"], "Cats Channel")
        self.assertTrue(src["query"])

    def test_find_source_video_skips_non_reaction(self):
        from clipper import youtube_source

        called = {"n": 0}

        def search(query, limit):
            called["n"] += 1
            return []

        src = youtube_source.find_source_video(
            transcript="Короче, слушайте историю...",
            bundle={"long_kind": "story", "topic": "история", "title": "История"},
            ctx={},
            search_fn=search,
        )
        self.assertIsNone(src)
        self.assertEqual(called["n"], 0)

    def test_build_query_from_quote(self):
        from clipper import youtube_source

        q = youtube_source.build_search_query(
            "Сейчас смотрим видео «Смешные коты» и смеёмся.",
            {"long_kind": "reaction"}, {}, [],
        )
        self.assertEqual(q, "Смешные коты")

    def test_source_video_lines(self):
        from clipper import youtube_source

        lines = youtube_source.source_video_lines({
            "title": "Оригинал", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "channel": "Автор",
        })
        self.assertEqual(lines[0], "Оригинальное видео (YouTube):")
        self.assertIn("Название: Оригинал", lines)
        self.assertIn("Ссылка: https://www.youtube.com/watch?v=dQw4w9WgXcQ", lines)
        self.assertIn("Канал: Автор", lines)


class SemanticCaptionTests(unittest.TestCase):
    def test_description_sidecar(self):
        from clipper import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "01_Test.mp4"
            path = pipeline._write_description_file(
                video, "«ЗАЙДИ В ДОМ» — Stintik", "Обсуждение со стрима Stintik.",
                ["#twitch", "#стрим"], "Stintik", "https://www.twitch.tv/videos/1", "4:13:45–4:15:45",
                source_video={
                    "title": "Смешные коты", "channel": "Cats Channel",
                    "url": "https://www.youtube.com/watch?v=BBBBBBBBBBB",
                },
            )
            self.assertIsNotNone(path)
            self.assertEqual(path.name, "01_Test.description.txt")
            text = path.read_text(encoding="utf-8")
            self.assertIn("«ЗАЙДИ В ДОМ» — Stintik", text)
            self.assertIn("Обсуждение со стрима Stintik.", text)
            self.assertIn("Оригинальное видео (YouTube):", text)
            self.assertIn("Название: Смешные коты", text)
            self.assertIn("Ссылка: https://www.youtube.com/watch?v=BBBBBBBBBBB", text)
            self.assertIn("Канал: Cats Channel", text)
            self.assertIn("Теги: #twitch #стрим", text)
            self.assertIn("Канал: Stintik", text)
            self.assertIn("4:13:45–4:15:45", text)
            self.assertTrue(text.endswith("\n"))


class NewFeatureTests(unittest.TestCase):
    def test_title_variants_and_llm_merge(self):
        from clipper import titles

        pf = ProfanityFilter("")
        ctx = {
            "channel": "stintik", "channel_display": "Stintik", "game": "Just Chatting",
            "kind": "long", "duration_minutes": 8.0, "top_phrase": "",
            "transcript": (
                "Однажды я пошёл в магазин и забыл кошелёк. "
                "Продавец сказал, что я могу вернуться позже. "
                "Это было очень смешно и неожиданно."
            ),
        }
        bundle = titles.fallback_long_bundle(ctx, pf)
        variants = bundle.get("title_variants") or []
        self.assertGreaterEqual(len(variants), 2)
        self.assertEqual(variants[0], bundle["title"])
        self.assertEqual(len({v.casefold() for v in variants}), len(variants))
        merged = titles._variants_from_raw(
            {"titles": ["Первый вариант", "Второй вариант"]},
            "Основной заголовок", pf, 70, ["Запасной вариант"],
        )
        self.assertEqual(merged[0], "Основной заголовок")
        self.assertGreaterEqual(len(merged), 2)
        self.assertLessEqual(len(merged), 3)

    def test_chapters_and_sentence_snap(self):
        from clipper import chapters, pipeline

        words = []
        t = 0.0
        for _ in range(30):
            for j in range(4):
                words.append({
                    "start": t, "end": t + 1.0,
                    "word": f"слово{j}" + ("." if j == 3 else ""),
                })
                t += 1.2
            t += 2.0
        dur = t
        ch = chapters.build_chapters(words, dur, target_count=4)
        self.assertGreaterEqual(len(ch), 3)
        self.assertEqual(ch[0]["time"], 0.0)
        self.assertIn("Главы:", chapters.format_chapters(ch))
        keep, info = pipeline._snap_keep_to_sentences(
            [(0.0, dur)], words, dur, 8.0, dur - 8.0, min_final=10.0,
        )
        self.assertTrue(info.get("snapped"))
        self.assertEqual(len(keep), 1)
        self.assertLess(keep[0][0], 12.0)
        self.assertGreater(keep[0][1], dur - 12.0)

    def test_shorts_helpers(self):
        from clipper import shorts

        words = [
            {"start": i * 0.3, "end": i * 0.3 + 0.25, "word": f"слово{i}" + ("!" if i % 10 == 0 else "")}
            for i in range(300)
        ]
        wins = shorts.pick_short_windows(words, 90.0, count=2)
        self.assertTrue(wins)
        self.assertLessEqual(len(wins), 2)
        for s, e in wins:
            self.assertLess(s, e)
            self.assertGreaterEqual(e - s, 20.0)
            self.assertLessEqual(e - s, 60.0)
        mapped = shorts.remap_words(
            [{"start": 5, "end": 6, "word": "a"}, {"start": 105, "end": 106, "word": "b"}],
            [(0.0, 10.0), (100.0, 120.0)],
        )
        self.assertEqual(len(mapped), 2)
        self.assertAlmostEqual(mapped[0]["start"], 5.0, places=2)
        self.assertAlmostEqual(mapped[1]["start"], 15.0, places=2)

    def test_history_rename_files(self):
        from clipper import history

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "output"
            folder = out / "chan" / "long" / "vid"
            folder.mkdir(parents=True)
            with mock.patch.object(history, "OUTPUT_DIR", out), \
                    mock.patch.object(history, "HISTORY_PATH", Path(tmp) / "history.json"):
                old = folder / "01_Старое название"
                (folder / "01_Старое название.mp4").write_bytes(b"mp4")
                (folder / "01_Старое название.jpg").write_bytes(b"jpg")
                (folder / "01_Старое название_preview.jpg").write_bytes(b"prev")
                (folder / "01_Старое название.description.txt").write_text("desc", encoding="utf-8")
                (folder / "01_Старое название.json").write_text(
                    json.dumps({"record": {"file": "chan/long/vid/01_Старое название.mp4"}}, ensure_ascii=False),
                    encoding="utf-8",
                )
                rec = {
                    "id": "abc123", "title": "Новое название",
                    "file": "chan/long/vid/01_Старое название.mp4",
                    "thumbnail": "chan/long/vid/01_Старое название.jpg",
                    "preview": "chan/long/vid/01_Старое название_preview.jpg",
                    "description_file": "chan/long/vid/01_Старое название.description.txt",
                }
                history.add_history(rec)
                updated = history.rename_record_files("abc123")
                self.assertIsNotNone(updated)
                self.assertIn("01_Новое название.mp4", updated["file"])
                self.assertTrue((out / updated["file"]).is_file())
                self.assertTrue((out / updated["preview"]).is_file())
                self.assertFalse((folder / "01_Старое название.mp4").exists())
                self.assertNotIn("Старое", (folder / "01_Новое название.json").read_text(encoding="utf-8"))

    def test_job_queue_is_sequential(self):
        import time
        from clipper.jobs import JobManager

        jm = JobManager()
        order = []

        def runner1(job):
            order.append("one")
            time.sleep(0.12)
            return ["one"]

        def runner2(job):
            order.append("two")
            return ["two"]

        j1 = jm.create("a", {}, runner1)
        j2 = jm.create("b", {}, runner2)
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if jm.get(j1.id).status == "done" and jm.get(j2.id).status == "done":
                break
            time.sleep(0.02)
        self.assertEqual(order, ["one", "two"])
        self.assertEqual(jm.get(j1.id).status, "done")
        self.assertEqual(jm.get(j2.id).status, "done")

    def test_render_drafts_applies_edits(self):
        from clipper import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            out = Path(tmp) / "out"
            dd = data / "drafts" / "abcdef123456"
            dd.mkdir(parents=True)
            (dd / "raw.mp4").write_bytes(b"raw")
            (dd / "stt.json").write_text(
                json.dumps({"words": [{"start": 1.0, "end": 1.5, "word": "привет"}], "transcript": "привет"}),
                encoding="utf-8",
            )
            draft = {
                "draft_id": "abcdef123456", "video_id": "1", "date_part": "2026-01-01",
                "channel": "chan", "channel_display": "Chan",
                "vod_min": 100.0, "vod_max": 500.0, "vod_start": 100.0, "vod_end": 480.0,
                "raw_file": "drafts/abcdef123456/raw.mp4",
                "title": "Старое", "title_variants": ["Старое"],
                "render_settings": {"make_shorts": False},
            }
            (dd / "draft.json").write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
            job = mock.Mock()
            job.cancelled = False
            job.log = mock.Mock()
            job.set_progress = mock.Mock()
            with mock.patch.object(pipeline, "DATA_DIR", data), \
                    mock.patch.object(pipeline, "OUTPUT_DIR", out), \
                    mock.patch.object(pipeline, "load_settings", return_value={}), \
                    mock.patch.object(pipeline, "process_media", return_value={"id": "rec1"}) as pm:
                res = pipeline.render_drafts(job, {"drafts": [{
                    "draft_id": "abcdef123456", "title": "Новое имя",
                    "description": "Описание", "start": 101.0, "end": 460.0, "frame_time": 200.0,
                }]})
            self.assertEqual(res, [{"id": "rec1"}])
            pm.assert_called_once()
            ctx = pm.call_args[0][6]
            self.assertEqual(ctx["override_title"], "Новое имя")
            self.assertEqual(ctx["override_description"], "Описание")
            self.assertEqual(ctx["draft_keep"], (1.0, 360.0))
            self.assertAlmostEqual(ctx["preview_at_sec"], 199.0, places=2)
            self.assertIn("cached_stt", ctx)
            self.assertFalse(dd.exists())

    def test_api_guards_and_page_sections(self):
        import app as appmod

        client = appmod.app.test_client()
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("draft-panel", html)
        self.assertIn("results-search", html)
        self.assertIn("queue-panel", html)
        blocked = client.post("/api/settings", json={}, headers={"Origin": "http://evil.example"})
        self.assertEqual(blocked.status_code, 403)
        bad_host = client.get("/api/ping", headers={"Host": "evil.example"})
        self.assertEqual(bad_host.status_code, 403)
        bad_draft = client.post("/api/drafts/render", json={"drafts": []})
        self.assertEqual(bad_draft.status_code, 400)


class LocalLlmTests(unittest.TestCase):
    def test_discover_prefers_ollama_and_falls_back(self):
        from clipper import local_llm

        class Resp:
            status_code = 200
            text = "{}"

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        def fake_get(url, timeout=1.0):
            if "11434" in url:
                return Resp({"models": [{"name": "qwen2.5:7b"}, {"name": "llama3:8b"}]})
            raise local_llm.requests.ConnectionError("closed")

        with mock.patch.object(local_llm.requests, "get", side_effect=fake_get):
            found = local_llm.discover_local_llm()
        self.assertTrue(found["found"])
        self.assertEqual(found["provider"], "Ollama")
        self.assertEqual(found["model"], "qwen2.5:7b")
        self.assertTrue(found["base_url"].endswith(":11434/v1"))

    def test_resolve_llm_config_uses_local_when_no_key(self):
        from clipper import local_llm

        with mock.patch.object(local_llm, "discover_local_llm", return_value={
            "found": True, "base_url": "http://127.0.0.1:1234/v1", "model": "local-model", "models": ["local-model"],
        }):
            cfg = local_llm.resolve_llm_config({
                "llm_base_url": "https://api.openai.com/v1", "llm_api_key": "", "llm_model": "gpt-4o-mini",
                "llm_autodetect": True,
            })
        self.assertEqual(cfg["base_url"], "http://127.0.0.1:1234/v1")
        self.assertEqual(cfg["model"], "local-model")
        self.assertEqual(cfg["api_key"], "")

    def test_check_connection_posts_test_prompt(self):
        from clipper import local_llm

        get_resp = mock.Mock(status_code=200, text="")
        get_resp.json.return_value = {"data": [{"id": "qwen"}]}
        post_resp = mock.Mock(status_code=200, text="")
        post_resp.json.return_value = {"choices": [{"message": {"content": "работает"}}]}
        with mock.patch.object(local_llm.requests, "get", return_value=get_resp), \
                mock.patch.object(local_llm.requests, "post", return_value=post_resp) as post:
            res = local_llm.check_llm_connection({
                "llm_base_url": "http://127.0.0.1:11434/v1", "llm_model": "qwen", "llm_api_key": "", "llm_autodetect": False,
            })
        self.assertTrue(res["ok"])
        self.assertIn("работает", res["reply"])
        self.assertTrue(post.called)

    def test_llm_api_routes_registered(self):
        import app as appmod

        client = appmod.app.test_client()
        with mock.patch.object(appmod.local_llm, "discover_local_llm", return_value={
            "found": True, "provider": "Ollama", "base_url": "http://127.0.0.1:11434/v1",
            "model": "qwen2.5:7b", "models": ["qwen2.5:7b"],
        }):
            r = client.get("/api/llm/discover")
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()["found"])
        with mock.patch.object(appmod.local_llm, "check_llm_connection", return_value={
            "ok": True, "provider": "Локальная LLM", "base_url": "http://127.0.0.1:11434/v1",
            "model": "qwen", "latency_ms": 12, "reply": "работает",
        }):
            r = client.post("/api/llm/check", json={"llm_model": "qwen"})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()["ok"])


class ShortSelectionTests(unittest.TestCase):
    def test_prefers_hook_and_complete_sentence(self):
        from clipper import shorts

        words = []
        # Скучный заполненный словами-паразитами фрагмент.
        for i in range(80):
            words.append({"start": i * 0.45, "end": i * 0.45 + 0.3, "word": "ну" if i % 2 else "типа"})
        # Фраза с вопросом-крючком и законченным концом.
        phrase = "Что случилось? Он реально сделал это невозможное!"
        for i, w in enumerate(phrase.split()):
            t = 50.0 + i * 0.5
            words.append({"start": t, "end": t + 0.4, "word": w})
        for i in range(25):
            t = 55.0 + i * 0.6
            words.append({"start": t, "end": t + 0.45, "word": "болтает" + ("." if i % 5 == 4 else "")})
        wins = shorts.pick_short_windows(words, 80.0, count=1, window_sec=38.0, min_sec=24.0)
        self.assertEqual(len(wins), 1)
        self.assertGreaterEqual(wins[0][0], 40.0)


class DraftPersistenceTests(unittest.TestCase):
    def test_saved_drafts_list_and_save(self):
        import app as appmod

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            dd = data / "drafts" / "abcdef123456"
            dd.mkdir(parents=True)
            (dd / "video.mp4").write_bytes(b"mp4")
            (dd / "draft.json").write_text(json.dumps({
                "draft_id": "abcdef123456", "raw_file": "drafts/abcdef123456/video.mp4",
                "raw_name": "video.mp4", "title": "Старое", "description": "",
                "vod_start": 100.0, "vod_end": 500.0, "vod_min": 90.0, "vod_max": 510.0,
                "frame_time": 20.0, "frame_options": [{"index": 1, "time": 20.0}],
            }, ensure_ascii=False), encoding="utf-8")
            client = appmod.app.test_client()
            with mock.patch.object(appmod, "DATA_DIR", data):
                listed = client.get("/api/drafts")
                self.assertEqual(listed.status_code, 200)
                items = listed.get_json()["items"]
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["video_url"], "/api/drafts/abcdef123456/video.mp4")
                saved = client.post("/api/drafts/save", json={"drafts": [{
                    "draft_id": "abcdef123456", "title": "Новое", "description": "Описание",
                    "start": 110.0, "end": 490.0, "frame_time": 55.0,
                }]})
                self.assertEqual(saved.status_code, 200)
                self.assertEqual(saved.get_json()["saved"], 1)
            meta = json.loads((dd / "draft.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["title"], "Новое")
            self.assertEqual(meta["description"], "Описание")
            self.assertEqual(meta["vod_start"], 110.0)
            self.assertEqual(meta["vod_end"], 490.0)
            self.assertEqual(meta["frame_time"], 55.0)

    def test_draft_versions_are_saved_and_restored(self):
        import app as appmod

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            dd = data / "drafts" / "abcdef123456"
            dd.mkdir(parents=True)
            (dd / "draft.json").write_text(json.dumps({
                "draft_id": "abcdef123456", "title": "Версия 0", "description": "",
            }, ensure_ascii=False), encoding="utf-8")
            client = appmod.app.test_client()
            with mock.patch.object(appmod, "DATA_DIR", data):
                # Первое сохранение создаёт версию с исходным названием.
                r = client.post("/api/drafts/save", json={"drafts": [{"draft_id": "abcdef123456", "title": "Версия 1"}]})
                self.assertEqual(r.status_code, 200)
                r = client.post("/api/drafts/save", json={"drafts": [{"draft_id": "abcdef123456", "title": "Версия 2"}]})
                self.assertEqual(r.status_code, 200)
                versions = client.get("/api/drafts/abcdef123456/versions").get_json()["versions"]
                self.assertGreaterEqual(len(versions), 2)
                # Самая новая версия — предыдущее состояние («Версия 1»).
                latest = versions[0]["name"]
                r = client.post(f"/api/drafts/abcdef123456/versions/{latest}/restore", json={})
                self.assertEqual(r.status_code, 200)
            meta = json.loads((dd / "draft.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["title"], "Версия 1")


class SubtitlesStylesTests(unittest.TestCase):
    def test_bold_and_highlight_ass(self):
        from clipper import subtitles

        cues = [{
            "start": 0.0, "end": 1.2, "text": "привет мир",
            "words": [
                {"start": 0.0, "end": 0.5, "text": "привет"},
                {"start": 0.5, "end": 1.0, "text": "мир"},
            ],
        }]
        bold = subtitles.build_ass(cues, width=1080, height=1920, vertical=True, style="bold")
        self.assertIn("Style: Bold", bold)
        self.assertIn("ПРИВЕТ МИР", bold)
        hl = subtitles.build_ass(cues, width=1080, height=1920, vertical=True, style="highlight")
        self.assertIn("Style: Highlight", hl)
        self.assertIn("{\\c&H0066D1FF&\\fscx112\\fscy112", hl)
        self.assertIn("ПРИВЕТ", hl)
        self.assertEqual(hl.count("Dialogue:"), 2)

    def test_pop_style_animated_and_reveals_words(self):
        from clipper import subtitles

        cues = [{
            "start": 0.0, "end": 1.6, "text": "привет мир снова",
            "words": [
                {"start": 0.0, "end": 0.4, "text": "привет"},
                {"start": 0.5, "end": 0.9, "text": "мир"},
                {"start": 1.0, "end": 1.4, "text": "снова"},
            ],
        }]
        pop = subtitles.build_ass(cues, width=1080, height=1920, vertical=True, style="pop")
        self.assertIn("Style: Pop", pop)
        self.assertIn("\\move(", pop)
        self.assertIn("\\fscx86\\fscy86\\t(0,130,\\fscx107\\fscy107)", pop)
        self.assertIn("\\c&H0000D7FF&\\fscx112\\fscy112", pop)
        lines = [line for line in pop.splitlines() if line.startswith("Dialogue:")]
        self.assertEqual(len(lines), 3)
        self.assertIn("ПРИВЕТ", lines[0])
        self.assertNotIn("МИР", lines[0])
        self.assertIn("ПРИВЕТ", lines[1])
        self.assertIn("МИР", lines[1])
        self.assertNotIn("СНОВА", lines[1])
        self.assertIn("СНОВА", lines[2])

    def test_pop_style_groups_short_phrases(self):
        from clipper import subtitles

        with tempfile.TemporaryDirectory() as tmp:
            words = [
                {"start": i * 0.4, "end": i * 0.4 + 0.3, "word": f"слово{i}"}
                for i in range(10)
            ]
            info = subtitles.write_subtitle_file(
                Path(tmp) / "pop.ass", words, [(0.0, 5.0)],
                width=1080, height=1920, vertical=True, style="pop",
            )
            self.assertIsNotNone(info)
            text = (Path(tmp) / "pop.ass").read_text(encoding="utf-8")
            self.assertIn("Style: Pop", text)
            # Pop режет фразы максимум по 3 слова, поэтому реплик минимум 4.
            self.assertGreaterEqual(info["cues"], 4)


class PerformanceTests(unittest.TestCase):
    def test_probe_media_cache_avoids_repeated_ffprobe(self):
        import json as _json
        from clipper import editor

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "video.mp4"
            p.write_bytes(b"123456")
            payload = _json.dumps({
                "format": {"duration": "12.5", "size": "6"},
                "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720, "r_frame_rate": "30/1"},
                    {"codec_type": "audio", "codec_name": "aac"},
                ],
            }).encode("utf-8")
            proc = mock.Mock(returncode=0, stdout=payload, stderr=b"")
            editor.clear_probe_cache()
            with mock.patch.object(editor, "_run", return_value=proc) as run:
                first = editor.probe_media(p)
                second = editor.probe_media(p)
            self.assertEqual(first["duration"], 12.5)
            self.assertEqual(second["width"], 1280)
            self.assertEqual(run.call_count, 1)
            editor.clear_probe_cache()

    def test_profanity_cache_limits_repeated_regex_scans(self):
        pf = ProfanityFilter("")
        for _ in range(500):
            self.assertFalse(pf.word_matches("обычноеслово"))
        self.assertEqual(len(pf._word_cache), 1)


class CropHelperTests(unittest.TestCase):
    def test_crop_x_for_focus(self):
        self.assertEqual(editor._crop_x_for_focus(1920, 1080, 0.0), 0)
        self.assertEqual(editor._crop_x_for_focus(1920, 1080, 1.0), 2333)
        x = editor._crop_x_for_focus(1920, 1080, 0.5)
        self.assertAlmostEqual(x, 1167, delta=2)

    def test_build_crop_x_expression(self):
        expr = editor.build_crop_x_expression([(0.0, 100), (5.0, 300), (10.0, 200)])
        self.assertEqual(expr, "if(lt(t,5.00),100,if(lt(t,10.00),300,200))")
        self.assertEqual(editor.build_crop_x_expression([]), "")


class RecordManagementTests(unittest.TestCase):
    def test_delete_record_files_and_disk_stats(self):
        from clipper import history

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "output"
            rec_dir = out / "chan" / "long" / "vid"
            rec_dir.mkdir(parents=True)
            video = rec_dir / "01_Test.mp4"
            preview = rec_dir / "01_Test_preview.jpg"
            preview_opt = rec_dir / "01_Test_preview_opt1.jpg"
            desc = rec_dir / "01_Test.description.txt"
            video.write_bytes(b"x" * 100)
            preview.write_bytes(b"p" * 20)
            preview_opt.write_bytes(b"o" * 10)
            desc.write_text("desc", encoding="utf-8")
            hist = root / "history.json"
            hist.write_text(json.dumps([{
                "id": "rec1", "title": "Test", "file": "chan/long/vid/01_Test.mp4",
                "preview": "chan/long/vid/01_Test_preview.jpg",
                "description_file": "chan/long/vid/01_Test.description.txt",
            }]), encoding="utf-8")
            with mock.patch.object(history, "OUTPUT_DIR", out), \
                    mock.patch.object(history, "HISTORY_PATH", hist):
                stats = history.disk_stats()
                self.assertEqual(stats["history_count"], 1)
                self.assertGreaterEqual(stats["output_bytes"], 100)
                res = history.delete_record_files("rec1")
                self.assertEqual(res["deleted_id"], "rec1")
                self.assertFalse(video.exists())
                self.assertFalse(preview.exists())
                self.assertFalse(preview_opt.exists())
                self.assertEqual(json.loads(hist.read_text(encoding="utf-8")), [])

    def test_edit_record_text_without_rerender(self):
        from clipper import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "output"
            rec = {
                "id": "rec2", "title": "Старое", "description": "Старое описание",
                "title_variants": ["Старое"], "file": "missing.mp4",
                "channel": "chan", "channel_display": "Chan", "chapters": [],
            }
            with mock.patch.object(pipeline, "OUTPUT_DIR", out), \
                    mock.patch.object(pipeline, "load_history", return_value=[dict(rec)]), \
                    mock.patch.object(pipeline, "write_history") as wh, \
                    mock.patch.object(pipeline, "load_settings", return_value={"llm_enabled": False}):
                updated = pipeline.update_record_meta("rec2", {
                    "title": "Новое название", "description": "Новое описание",
                    "title_variants": ["Новое название", "Вариант 2"],
                })
            self.assertEqual(updated["title"], "Новое название")
            self.assertEqual(updated["description"], "Новое описание")
            self.assertEqual(updated["title_variants"], ["Новое название", "Вариант 2"])
            wh.assert_called_once()

    def test_bulk_delete_api_route(self):
        import app as appmod

        client = appmod.app.test_client()
        with mock.patch.object(appmod, "trash_record_files", side_effect=lambda rid: {
            "ok": True, "moved": 2,
        } if rid == "okid" else None):
            r = client.post("/api/history/bulk-delete", json={"ids": ["okid", "missing"]})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["deleted"], ["okid"])
        self.assertEqual(data["failed"], ["missing"])
        self.assertEqual(data["freed_bytes"], 0)

    def test_trash_move_restore_and_purge(self):
        from clipper import history

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "output"
            rec_dir = out / "chan" / "long" / "vid"
            rec_dir.mkdir(parents=True)
            video = rec_dir / "01_Ролик.mp4"
            preview = rec_dir / "01_Ролик_preview.jpg"
            video.write_bytes(b"1234567890")
            preview.write_bytes(b"preview")
            hist = root / "history.json"
            hist.write_text(json.dumps([{
                "id": "rec-trash", "title": "Ролик", "file": "chan/long/vid/01_Ролик.mp4",
                "preview": "chan/long/vid/01_Ролик_preview.jpg",
            }], ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(history, "OUTPUT_DIR", out), mock.patch.object(history, "HISTORY_PATH", hist):
                res = history.trash_record_files("rec-trash")
                self.assertTrue(res["ok"])
                self.assertEqual(res["moved"], 2)
                self.assertFalse(video.exists())
                self.assertEqual(history.load_history(), [])
                self.assertEqual(history.trash_stats()["count"], 1)
                top = history.trash_stats()["items"][0]
                r = history.restore_trash(top["trash_id"])
                self.assertTrue(r["ok"])
                self.assertTrue(video.is_file())
                self.assertTrue(preview.is_file())
                self.assertEqual(len(history.load_history()), 1)
                again = history.trash_record_files("rec-trash")
                purged = history.purge_trash(again["trash_id"])
                self.assertEqual(purged["removed"], 1)
                self.assertGreater(purged["freed_bytes"], 10)
                self.assertEqual(history.load_history(), [])
                self.assertEqual(history.trash_stats()["count"], 0)

    def test_export_cleanup_old_folders(self):
        import os
        import time
        from clipper import export

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "export"
            root.mkdir()
            old = root / "old_export"
            new = root / "new_export"
            old.mkdir(); new.mkdir()
            (old / "a.mp4").write_bytes(b"x" * 100)
            (new / "b.mp4").write_bytes(b"y" * 50)
            now = time.time()
            os.utime(old, (now - 10 * 86400, now - 10 * 86400))
            with mock.patch.object(export, "EXPORT_DIR", root):
                res = export.cleanup_old_exports(keep_days=5)
            self.assertEqual(res["removed"], 1)
            self.assertGreaterEqual(res["freed_bytes"], 100)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())


class EvalSelectionTests(unittest.TestCase):
    def test_words_from_transcript_and_metrics(self):
        from clipper import eval_selection

        words = eval_selection.words_from_transcript("Привет! Как дела? Нормально.", 30.0)
        self.assertEqual(len(words), 4)
        self.assertLess(words[0]["start"], words[-1]["start"])
        self.assertGreaterEqual(words[0]["start"], 0.0)
        self.assertLessEqual(words[-1]["end"], 30.0)
        self.assertAlmostEqual(eval_selection._iou((0, 10), (5, 15)), 5 / 15, places=4)
        ref = {
            "name": "ref1", "duration": 90.0,
            "expected": [[10.0, 40.0], [50.0, 80.0]],
            "words": [{"start": 0.0, "end": 1.0, "word": "тест"}],
        }
        with mock.patch("clipper.shorts.pick_short_windows", return_value=[(10.0, 40.0), (50.0, 80.0)]):
            res = eval_selection.evaluate_set(ref)
        self.assertEqual(res["avg_iou"], 1.0)
        self.assertEqual(res["recall"], 1.0)
        self.assertEqual(res["precision"], 1.0)
        self.assertEqual(res["f1"], 1.0)
        self.assertEqual(len(res["matches"]), 2)

    def test_eval_api_routes(self):
        import app as appmod

        client = appmod.app.test_client()
        with mock.patch.object(appmod.eval_selection, "load_reference_sets", return_value=[
            {"name": "ref1", "duration": 100, "expected": [[0, 30]], "transcript": "текст"},
        ]):
            r = client.get("/api/eval/reference")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["count"], 1)
        with mock.patch.object(appmod.eval_selection, "evaluate_all", return_value={
            "ok": True, "count": 1,
            "summary": {"avg_iou": 0.5, "recall": 0.5, "precision": 0.5, "f1": 0.5},
            "results": [{"name": "ref1", "avg_iou": 0.5, "recall": 0.5, "precision": 0.5, "f1": 0.5}],
        }):
            r = client.post("/api/eval/run", json={})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["summary"]["f1"], 0.5)
        with mock.patch.object(appmod.eval_selection, "build_starter_sets", return_value=[{
            "name": "s1", "duration": 100, "expected": [[0, 30]], "transcript": "текст",
        }]), mock.patch.object(appmod.eval_selection, "load_reference_sets", return_value=[]), \
                mock.patch.object(appmod.eval_selection, "save_reference_sets") as save, \
                mock.patch.object(appmod.eval_selection, "evaluate_all", return_value={
                    "ok": True, "count": 1, "summary": {"avg_iou": 0.0, "recall": 0.0, "precision": 0.0, "f1": 0.0},
                    "results": [],
                }):
            r = client.post("/api/eval/build_starter", json={})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["built"], 1)
            save.assert_called_once()


class ReferenceManualTests(unittest.TestCase):
    def test_add_reference_from_history_route(self):
        import app as appmod

        client = appmod.app.test_client()
        saved = {}
        record = {
            "id": "rec1", "title": "Ролик", "channel": "chan", "duration": 120.0,
            "file": "missing.mp4", "description": "Привет как дела",
        }
        with mock.patch.object(appmod, "_history_record", return_value=record), \
                mock.patch.object(appmod.eval_selection, "load_reference_sets", return_value=[]), \
                mock.patch.object(appmod.eval_selection, "words_from_transcript", return_value=[
                    {"start": 0.0, "end": 1.0, "word": "привет"},
                ]), \
                mock.patch.object(appmod.eval_selection, "save_reference_sets",
                                  side_effect=lambda sets: saved.update({"sets": sets}) or sets):
            r = client.post("/api/history/rec1/reference", json={"expected": [[10, 40], [60, 90]]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["count"], 1)
        ref = saved["sets"][0]
        self.assertEqual(ref["source"], "manual")
        self.assertEqual(ref["expected"], [[10.0, 40.0], [60.0, 90.0]])
        self.assertEqual(ref["words"][0]["word"], "привет")
        # Некорректные окна не принимаются.
        with mock.patch.object(appmod, "_history_record", return_value=record):
            r = client.post("/api/history/rec1/reference", json={"expected": [[50, 10]]})
            self.assertEqual(r.status_code, 400)


class QueueControlsTests(unittest.TestCase):
    def test_pause_resume_and_priority(self):
        import time
        from clipper.jobs import JobManager

        jm = JobManager()
        gate = mock.Mock()
        gate.wait.return_value = True
        events = []

        def blocker(job):
            events.append("blocker-start")
            time.sleep(0.25)
            events.append("blocker-end")
            return []

        def runner(name):
            def _run(job):
                events.append(name)
                return []
            return _run

        j1 = jm.create("a", {}, blocker)
        j2 = jm.create("b", {}, runner("low"))
        j3 = jm.create("c", {}, runner("high"))
        time.sleep(0.05)
        self.assertTrue(jm.pause(j2.id))
        self.assertTrue(jm.get(j2.id).paused)
        self.assertTrue(jm.set_priority(j3.id, 5))
        # Пока первая задача выполняется, вторая на паузе, третья с высоким приоритетом.
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if jm.get(j1.id).status == "done" and jm.get(j3.id).status == "done":
                break
            time.sleep(0.02)
        self.assertEqual(jm.get(j3.id).status, "done")
        self.assertEqual(jm.get(j2.id).status, "queued")
        self.assertTrue(jm.resume(j2.id))
        deadline = time.time() + 3.0
        while time.time() < deadline and jm.get(j2.id).status != "done":
            time.sleep(0.02)
        self.assertEqual(jm.get(j2.id).status, "done")
        self.assertEqual(events[0], "blocker-start")
        self.assertLess(events.index("high"), events.index("low"))

    def test_running_job_soft_pause_and_resume(self):
        import time
        from clipper.jobs import JobManager

        jm = JobManager()
        started = threading.Event() if False else None
        ready = mock.Mock()
        ready.wait.return_value = True
        events = []

        def runner(job):
            events.append("start")
            # Ждём, пока тест поставит паузу, и проверяем, что wait_if_paused блокирует шаг.
            deadline = time.time() + 2.0
            while time.time() < deadline and not job.paused:
                time.sleep(0.01)
            job.wait_if_paused()
            events.append("resumed")
            return []

        j = jm.create("a", {}, runner)
        deadline = time.time() + 2.0
        while time.time() < deadline and not events:
            time.sleep(0.01)
        self.assertTrue(jm.pause(j.id))
        self.assertTrue(jm.get(j.id).paused)
        time.sleep(0.15)
        self.assertEqual(events, ["start"])
        self.assertTrue(jm.resume(j.id))
        deadline = time.time() + 2.0
        while time.time() < deadline and jm.get(j.id).status != "done":
            time.sleep(0.02)
        self.assertEqual(events, ["start", "resumed"])
        self.assertEqual(jm.get(j.id).status, "done")

    def test_queue_control_routes(self):
        import app as appmod

        client = appmod.app.test_client()
        job = mock.Mock()
        job.priority = 0
        with mock.patch.object(appmod.manager, "pause", return_value=True):
            self.assertEqual(client.post("/api/jobs/abc/pause", json={}).status_code, 200)
        with mock.patch.object(appmod.manager, "resume", return_value=True):
            self.assertEqual(client.post("/api/jobs/abc/resume", json={}).status_code, 200)
        def fake_set_priority(_jid, value):
            job.priority = value
            return True

        with mock.patch.object(appmod.manager, "get", return_value=job), \
                mock.patch.object(appmod.manager, "set_priority", side_effect=fake_set_priority):
            r = client.post("/api/jobs/abc/priority", json={"delta": 1})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["priority"], 1)


class CancelBehaviorTests(unittest.TestCase):
    def test_cancel_queued_job_is_immediate_and_not_executed(self):
        import threading
        import time
        from clipper.jobs import JobManager

        jm = JobManager()
        started = threading.Event()
        release = threading.Event()
        ran = []

        def blocker(job):
            started.set()
            release.wait(3.0)
            return []

        def next_runner(job):
            ran.append("next")
            return []

        first = jm.create("a", {}, blocker)
        self.assertTrue(started.wait(2.0))
        queued = jm.create("b", {}, next_runner)
        time.sleep(0.05)
        self.assertEqual(queued.status, "queued")
        self.assertTrue(jm.cancel(queued.id))
        self.assertEqual(queued.status, "cancelled")
        self.assertEqual(queued.stage, "Отменено")
        self.assertIsNotNone(queued.finished_at)
        release.set()
        deadline = time.time() + 3.0
        while time.time() < deadline and first.status != "done":
            time.sleep(0.02)
        self.assertEqual(first.status, "done")
        self.assertNotIn("next", ran)

    def test_cancel_running_job_releases_worker_for_next(self):
        import threading
        import time
        from clipper.jobs import JobManager

        jm = JobManager()
        started = threading.Event()

        def long_runner(job):
            started.set()
            while not job.cancelled:
                job.wait_if_paused()
                time.sleep(0.02)
            raise RuntimeError("cancelled")

        first = jm.create("a", {}, long_runner)
        self.assertTrue(started.wait(2.0))
        nxt = jm.create("b", {}, lambda job: [])
        time.sleep(0.05)
        self.assertEqual(nxt.status, "queued")
        self.assertTrue(jm.cancel(first.id))
        self.assertEqual(first.stage, "Отмена запрошена…")
        deadline = time.time() + 3.0
        while time.time() < deadline and (first.status != "cancelled" or nxt.status != "done"):
            time.sleep(0.02)
        self.assertEqual(first.status, "cancelled")
        self.assertEqual(nxt.status, "done")

    def test_pause_point_and_editor_run_abort_on_cancel(self):
        import time
        from clipper import editor, pipeline
        from clipper.jobs import Job

        job = Job("a", {})
        job.cancel()
        with self.assertRaises(pipeline.JobCancelled):
            pipeline._pause_point(job)
        t0 = time.time()
        with self.assertRaises(RuntimeError):
            editor._run(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                timeout=10, cancel_cb=lambda: True,
            )
        self.assertLess(time.time() - t0, 3.0)


class VodCacheLimitTests(unittest.TestCase):
    def test_prunes_oldest_cache_files_over_limit(self):
        import os
        from clipper import editor

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            files = []
            for i, name in enumerate(("old.mp4", "mid.mp4", "new.mp4")):
                p = cache / name
                p.write_bytes(b"x" * 1024)
                os.utime(p, (1000 + i * 10, 1000 + i * 10))
                files.append(p)
            limit_gb = 2500.0 / (1024 ** 3)
            res = editor.enforce_vod_cache_limit(limit_gb=limit_gb, cache_dir=cache)
            self.assertEqual(res["removed"], 1)
            self.assertFalse(files[0].exists())
            self.assertTrue(files[1].exists())
            self.assertTrue(files[2].exists())
            self.assertLessEqual(res["remaining_bytes"], 2500)
            # Файл keep не удаляется, даже если он самый старый.
            p_keep = cache / "keep.mp4"
            p_keep.write_bytes(b"y" * 1024)
            os.utime(p_keep, (500, 500))
            res2 = editor.enforce_vod_cache_limit(limit_gb=2200.0 / (1024 ** 3), cache_dir=cache, keep=p_keep)
            self.assertTrue(p_keep.exists())
            self.assertEqual(res2["removed"], 1)


class LocalDraftTests(unittest.TestCase):
    def test_local_draft_creates_editable_drafts_with_hardlink(self):
        from clipper import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            imports = data / "imports"
            imports.mkdir(parents=True)
            src = imports / "abcdef123456.mp4"
            src.write_bytes(b"video")
            out = root / "output"
            cache = root / "cache"
            job = mock.Mock()
            job.cancelled = False
            job.log = mock.Mock()
            job.set_progress = mock.Mock()
            job.id = "job-local-draft"
            bundle = {
                "title": "Локальный черновик", "title_variants": ["Локальный черновик", "Второй вариант"],
                "description": "Описание", "hashtags": ["#local"], "topic": "Тема",
                "long_kind": "story", "source_query": "",
            }
            with mock.patch.object(pipeline, "DATA_DIR", data), \
                    mock.patch.object(pipeline, "OUTPUT_DIR", out), \
                    mock.patch.object(pipeline, "CACHE_DIR", cache), \
                    mock.patch.object(pipeline.editor, "probe_media", return_value={"duration": 1500.0}), \
                    mock.patch.object(pipeline.stt, "transcribe", return_value={
                        "words": [{"start": 1.0, "end": 1.4, "word": "привет"}], "text": "привет",
                    }), \
                    mock.patch.object(pipeline.titles, "generate_long_bundle", return_value=bundle), \
                    mock.patch.object(pipeline.thumbnails, "_extract_frame", return_value=False):
                res = pipeline._run_local_vod(job, {
                    "censor_enabled": False, "long_minutes": 10, "long_count": 2,
                }, {"file_id": "abcdef123456", "name": "Запись.mp4", "draft": True})
            self.assertEqual(len(res), 2)
            self.assertTrue(all(r.get("draft") for r in res))
            for item in res:
                dd = data / "drafts" / item["draft_id"]
                self.assertTrue((dd / "draft.json").is_file())
                self.assertTrue((dd / "stt.json").is_file())
                self.assertTrue((dd / item["raw_name"]).is_file())
                self.assertEqual(item["source_type"], "local")
                self.assertEqual(item["vod_min"], 0.0)
                self.assertEqual(item["raw_duration"], 1500.0)
                self.assertIn("video_url", item)


class ChunkedUploadTests(unittest.TestCase):
    def test_chunked_upload_resume_rerequest_and_complete(self):
        import io
        import app as appmod

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            client = appmod.app.test_client()
            with mock.patch.object(appmod, "DATA_DIR", data), \
                    mock.patch.object(appmod.editor, "probe_media", return_value={
                        "duration": 12.0, "width": 640, "height": 360,
                    }):
                init = client.post("/api/local/upload/init", json={
                    "name": "Большой стрим.mp4", "size": 5, "fingerprint": "file|5|1",
                })
                self.assertEqual(init.status_code, 200)
                up = init.get_json()
                uid = up["upload_id"]
                c1 = client.post(
                    f"/api/local/upload/chunk/{uid}",
                    data={"offset": "0", "chunk": (io.BytesIO(b"hel"), "blob")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(c1.status_code, 200)
                self.assertEqual(c1.get_json()["received"], 3)
                # Повторный init с тем же файлом возвращает точку докачки.
                again = client.post("/api/local/upload/init", json={
                    "name": "Большой стрим.mp4", "size": 5, "fingerprint": "file|5|1",
                }).get_json()
                self.assertEqual(again["upload_id"], uid)
                self.assertEqual(again["uploaded_bytes"], 3)
                # Неверный offset отклоняется.
                bad = client.post(
                    f"/api/local/upload/chunk/{uid}",
                    data={"offset": "0", "chunk": (io.BytesIO(b"x"), "blob")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(bad.status_code, 409)
                c2 = client.post(
                    f"/api/local/upload/chunk/{uid}",
                    data={"offset": "3", "chunk": (io.BytesIO(b"lo"), "blob")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(c2.status_code, 200)
                done = client.post(f"/api/local/upload/complete/{uid}", json={})
                self.assertEqual(done.status_code, 200)
                payload = done.get_json()
                self.assertEqual(payload["name"], "Большой стрим.mp4")
                dest = data / "imports" / f"{payload['file_id']}.mp4"
                self.assertEqual(dest.read_bytes(), b"hello")
                self.assertFalse((data / "imports" / ".upload_sessions" / f"{uid}.json").exists())

    def test_cleanup_removes_old_imports_and_sessions(self):
        import os
        import time
        from clipper import history

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            cache = data / "cache"
            imports = data / "imports"
            sessions = imports / ".upload_sessions"
            sessions.mkdir(parents=True)
            cache.mkdir(parents=True)
            old_video = imports / "old.mp4"
            new_video = imports / "new.mp4"
            old_session = sessions / "abc.part"
            new_session = sessions / "def.part"
            for p in (old_video, new_video, old_session, new_session):
                p.write_bytes(b"1234")
            now = time.time()
            os.utime(old_video, (now - 8 * 86400, now - 8 * 86400))
            os.utime(old_session, (now - 2 * 86400, now - 2 * 86400))
            with mock.patch.object(history, "DATA_DIR", data), mock.patch.object(history, "CACHE_DIR", cache):
                res = history.cleanup_temp()
                stats = history.disk_stats()
            self.assertTrue(res["ok"])
            self.assertFalse(old_video.exists())
            self.assertFalse(old_session.exists())
            self.assertTrue(new_video.exists())
            self.assertTrue(new_session.exists())
            self.assertGreaterEqual(stats["imports_bytes"], 4)


class ExportTests(unittest.TestCase):
    def test_export_record_copies_files_and_writes_metadata(self):
        from clipper import export

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "output"
            rec_dir = out / "chan" / "long" / "vid"
            rec_dir.mkdir(parents=True)
            (rec_dir / "01_Ролик.mp4").write_bytes(b"video")
            (rec_dir / "01_Ролик_preview.jpg").write_bytes(b"preview")
            (rec_dir / "01_Ролик.description.txt").write_text("desc", encoding="utf-8")
            shorts_dir = rec_dir / "shorts"
            shorts_dir.mkdir()
            (shorts_dir / "short_1.mp4").write_bytes(b"short")
            (shorts_dir / "short_1.jpg").write_bytes(b"short-preview")
            rec = {
                "id": "rec1", "title": "Ролик", "description": "Описание", "channel": "mychan",
                "channel_display": "MyChan", "hashtags": ["#tag1", "#tag2"],
                "file": "chan/long/vid/01_Ролик.mp4",
                "preview": "chan/long/vid/01_Ролик_preview.jpg",
                "description_file": "chan/long/vid/01_Ролик.description.txt",
                "duration": 123.0, "source_url": "https://www.twitch.tv/videos/1",
                "chapters": [{"time": 0.0, "title": "Начало"}],
                "shorts": [{
                    "title": "Ролик #shorts", "file": "chan/long/vid/shorts/short_1.mp4",
                    "preview": "chan/long/vid/shorts/short_1.jpg", "duration": 30.0, "hook": "Что случилось?",
                }],
            }
            with mock.patch.object(export, "OUTPUT_DIR", out), \
                    mock.patch.object(export, "EXPORT_DIR", out / "export"), \
                    mock.patch.object(export, "TEMPLATES_PATH", root / "templates.json"), \
                    mock.patch.object(export, "load_history", return_value=[rec]):
                export.save_template("mychan", {
                    "title": "[{channel}] {title}",
                    "description": "{hook}\n{hashtags}",
                    "tags": "{hashtags} #custom",
                })
                res = export.export_record("rec1")
            self.assertTrue(res["ok"])
            self.assertEqual(res["template"], "mychan")
            self.assertEqual(res["items"], 2)
            exp = Path(res["export_dir"])
            self.assertTrue((exp / "metadata.json").is_file())
            self.assertTrue((exp / "metadata.csv").is_file())
            meta = json.loads((exp / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["template"], "mychan")
            main = meta["items"][0]
            self.assertEqual(main["title"], "[mychan] Ролик")
            self.assertIn("#tag1", main["tags"])
            self.assertIn("#custom", main["tags"])
            self.assertTrue(main["file"].endswith(".mp4"))
            self.assertTrue((exp / main["file"]).is_file())
            self.assertTrue((exp / main["preview"]).is_file())
            short = meta["items"][1]
            self.assertEqual(short["type"], "short")
            self.assertTrue(short["file"].endswith(".mp4"))
            self.assertTrue(short["file"].startswith("shorts/"))
            self.assertTrue((exp / short["file"]).is_file())
            self.assertTrue((exp / short["preview"]).is_file())
            csv_text = (exp / "metadata.csv").read_text(encoding="utf-8-sig")
            self.assertIn("mychan", csv_text)
            self.assertIn("#shorts", csv_text)

    def test_export_api_routes(self):
        import app as appmod

        client = appmod.app.test_client()
        r = client.get("/api/export/templates")
        self.assertEqual(r.status_code, 200)
        self.assertIn("default", r.get_json()["names"])
        with mock.patch.object(appmod, "_history_record", return_value={"id": "rec1"}), \
                mock.patch.object(appmod.export_mod, "export_record", return_value={
                    "ok": True, "record_id": "rec1", "template": "default", "items": 1,
                    "files": ["metadata.json"], "errors": [], "export_dir": "x", "export_rel": "export/x",
                }):
            r = client.post("/api/history/rec1/export", json={"template": "default"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["export_rel"], "export/x")


class LocalImportTests(unittest.TestCase):
    def test_local_chunks_respects_length_and_count(self):
        from clipper import pipeline

        chunks = pipeline._local_chunks([], 7200.0, {"long_minutes": 20, "long_count": 2})
        self.assertEqual(len(chunks), 2)
        self.assertAlmostEqual(chunks[0][1] - chunks[0][0], 1200.0, places=1)
        self.assertAlmostEqual(chunks[1][1] - chunks[1][0], 1200.0, places=1)
        self.assertEqual(chunks[0][0], 0.0)
        auto = pipeline._local_chunks([], 7200.0, {"long_minutes": 0, "long_count": 0})
        self.assertEqual(len(auto), 4)
        self.assertEqual(auto[0][0], 0.0)
        self.assertEqual(auto[-1][1], 7200.0)

    def test_upload_endpoint_saves_video(self):
        import io
        import app as appmod

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            client = appmod.app.test_client()
            with mock.patch.object(appmod, "DATA_DIR", data), \
                    mock.patch.object(appmod.editor, "probe_media", return_value={
                        "duration": 42.5, "width": 1280, "height": 720,
                    }):
                r = client.post(
                    "/api/local/upload",
                    data={"file": (io.BytesIO(b"fake-video-bytes"), "Мой стрим.MP4")},
                    content_type="multipart/form-data",
                )
            self.assertEqual(r.status_code, 200)
            payload = r.get_json()
            self.assertTrue(payload["ok"])
            fid = payload["file_id"]
            self.assertEqual(payload["duration"], 42.5)
            self.assertTrue((data / "imports" / f"{fid}.mp4").is_file())
            self.assertEqual(payload["name"], "Мой стрим.MP4")

    def test_local_job_requires_file_id(self):
        import app as appmod

        client = appmod.app.test_client()
        r = client.post("/api/jobs", json={"mode": "local"})
        self.assertEqual(r.status_code, 400)

    def test_run_local_vod_uses_chunks_and_cached_stt(self):
        from clipper import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            imports = data / "imports"
            imports.mkdir(parents=True)
            src = imports / "abcdef123456.mp4"
            src.write_bytes(b"video")
            out = root / "output"
            cache = root / "cache"
            job = mock.Mock()
            job.cancelled = False
            job.log = mock.Mock()
            job.set_progress = mock.Mock()
            job.id = "job-local"

            def fake_process(job_arg, settings, raw_path, workdir, out_dir, index, ctx, used, pct):
                return {"id": f"rec{index}", "mode": ctx.get("source_type"), "draft_keep": ctx.get("draft_keep")}

            with mock.patch.object(pipeline, "DATA_DIR", data), \
                    mock.patch.object(pipeline, "OUTPUT_DIR", out), \
                    mock.patch.object(pipeline, "CACHE_DIR", cache), \
                    mock.patch.object(pipeline.editor, "probe_media", return_value={"duration": 1500.0}), \
                    mock.patch.object(pipeline.stt, "transcribe", return_value={
                        "words": [{"start": 1.0, "end": 1.4, "word": "привет"}], "text": "привет",
                    }), \
                    mock.patch.object(pipeline, "process_media", side_effect=fake_process) as pm:
                res = pipeline._run_local_vod(job, {
                    "censor_enabled": False, "long_minutes": 10, "long_count": 2,
                    "make_shorts": True,
                }, {"file_id": "abcdef123456", "name": "Запись стрима.mp4"})
            self.assertEqual(len(res), 2)
            self.assertEqual(pm.call_count, 2)
            first_ctx = pm.call_args_list[0][0][6]
            second_ctx = pm.call_args_list[1][0][6]
            self.assertTrue(first_ctx["long_mode"])
            self.assertEqual(first_ctx["source_type"], "local")
            self.assertEqual(first_ctx["cached_stt"]["words"][0]["word"], "привет")
            self.assertEqual(first_ctx["draft_keep"], (0.0, 600.0))
            self.assertEqual(second_ctx["draft_keep"], (900.0, 1500.0))


class AlertOverlayTests(unittest.TestCase):
    def test_detects_bright_donation_banner(self):
        from PIL import Image, ImageDraw
        from clipper import thumbnails

        img = Image.new("RGB", (1280, 720), (28, 24, 40))
        draw = ImageDraw.Draw(img)
        draw.rectangle([70, 45, 540, 150], fill=(30, 110, 250))
        result = thumbnails._detect_alert_overlay(img)
        self.assertGreater(result["score"], 0.3)
        self.assertTrue(result["boxes"])

    def test_removes_detected_alert_overlay(self):
        from PIL import Image, ImageDraw
        from clipper import thumbnails

        img = Image.new("RGB", (1280, 720), (28, 24, 40))
        draw = ImageDraw.Draw(img)
        draw.rectangle([70, 45, 540, 150], fill=(30, 110, 250))
        det = thumbnails._detect_alert_overlay(img)
        self.assertTrue(det["boxes"])
        self.assertIn("nx", det["boxes"][0])
        fixed = thumbnails._remove_alert_overlay(img, det)
        self.assertEqual(fixed.size, img.size)
        # В центре плашки цвет должен заметно измениться после inpaint.
        before = img.getpixel((300, 100))
        after = fixed.getpixel((300, 100))
        self.assertNotEqual(before, after)

    def test_plain_dark_frame_has_no_alert(self):
        from PIL import Image
        from clipper import thumbnails

        img = Image.new("RGB", (1280, 720), (20, 18, 28))
        result = thumbnails._detect_alert_overlay(img)
        self.assertEqual(result["score"], 0.0)
        self.assertEqual(result["boxes"], [])


class AudioEventsTests(unittest.TestCase):
    def test_peak_detection_and_window_score(self):
        from clipper import audio_events

        rms = [(0.5, 100), (1.0, 110), (1.5, 100), (2.0, 900), (2.5, 1000), (3.0, 120), (3.5, 100)]
        peaks = audio_events.detect_peaks_from_rms(rms)
        self.assertTrue(peaks)
        self.assertGreater(peaks[0]["score"], 0.3)
        self.assertGreater(audio_events.score_window(peaks, 1.8, 3.0), 0.3)
        self.assertEqual(audio_events.score_window(peaks, 5.0, 6.0), 0.0)

    def test_short_window_prefers_loud_reaction(self):
        from clipper import shorts

        words = []
        # Два одинаково связных окна; во втором есть громкая реакция.
        for base in (0.0, 60.0):
            for i, w in enumerate("Что случилось? Он реально сделал это невозможное!".split()):
                t = base + 5 + i * 0.5
                words.append({"start": t, "end": t + 0.4, "word": w})
            for i in range(20):
                t = base + 10 + i * 0.6
                words.append({"start": t, "end": t + 0.45, "word": "говорит"})
        peaks = [{"start": 66.0, "end": 70.0, "time": 68.0, "score": 1.0}]
        wins = shorts.pick_short_windows(
            words, 130.0, count=1, window_sec=30.0, min_sec=24.0, max_sec=32.0, energy_peaks=peaks,
        )
        self.assertEqual(len(wins), 1)
        self.assertGreaterEqual(wins[0][0], 50.0)

    def test_highlights_use_loud_peak(self):
        from clipper import long_edits

        words = [
            {"start": 10.0, "end": 10.5, "word": "Что"},
            {"start": 10.5, "end": 11.0, "word": "случилось?"},
            {"start": 50.0, "end": 50.5, "word": "Просто"},
            {"start": 50.5, "end": 51.0, "word": "говорим."},
        ]
        peaks = [{"start": 49.0, "end": 52.0, "time": 50.5, "score": 1.0}]
        hl = long_edits.find_highlights(words, 70.0, limit=2, energy_peaks=peaks)
        self.assertTrue(any(abs(h["time"] - 50.0) < 2.0 for h in hl))


class LongEditingTests(unittest.TestCase):
    def test_long_cleanup_cuts_ads_pauses_and_filler(self):
        from clipper import long_edits

        words = []

        def add_seg(start, end, texts):
            dt = (end - start) / max(1, len(texts))
            for i, t in enumerate(texts):
                words.append({"start": start + i * dt, "end": start + i * dt + dt * 0.7, "word": t})

        # Обычная речь до рекламы.
        add_seg(10, 30, ["сегодня", "играем", "и", "обсуждаем", "новости", "."])
        # Рекламный блок с промокодом.
        add_seg(100, 112, ["промокод", "скидка", "подключайся", "по", "ссылке", "в", "описании", "розыгрыш", "."])
        # Обычная речь после рекламы.
        add_seg(130, 150, ["продолжаем", "смотреть", "что", "происходит", "дальше", "!"])
        # Длинная пауза 8 секунд (между концом 150 и началом 160).
        add_seg(160, 180, ["это", "был", "интересный", "момент", "."])
        # «Вода»: много слов-паразитов.
        add_seg(260, 270, ["ну", "типа", "короче", "вот", "ну", "это", "самое", "типа", "вот", "ну", "короче", "блин"])
        add_seg(280, 300, ["и", "вот", "финальная", "мысль", "стрима", "."])
        keep = [(0.0, 320.0)]
        new_keep, info = long_edits.plan_long_cleanup(words, keep, 320.0, min_final=240.0)
        self.assertGreater(info["ads"], 0)
        self.assertGreater(info["silences"], 0)
        self.assertGreater(info["filler"], 0)
        self.assertGreater(info["removed_sec"], 5.0)
        total = sum(e - s for s, e in new_keep)
        self.assertGreaterEqual(total, 240.0)
        # Рекламный интервал должен быть вырезан.
        self.assertFalse(any(s <= 106 <= e for s, e in new_keep))

    def test_long_cleanup_keeps_minimum_duration(self):
        from clipper import long_edits

        words = [{"start": i * 0.5, "end": i * 0.5 + 0.3, "word": "слово"} for i in range(960)]
        words += [{"start": 100 + i * 0.5, "end": 100.1 + i * 0.5, "word": "промокод"} for i in range(3)]
        keep, info = long_edits.plan_long_cleanup(words, [(0.0, 480.0)], 480.0, min_final=480.0)
        self.assertEqual(info["removed_sec"], 0.0)
        self.assertEqual(len(keep), 1)

    def test_find_highlights(self):
        from clipper import long_edits

        words = [
            {"start": 10.0, "end": 10.4, "word": "Что"},
            {"start": 10.4, "end": 10.8, "word": "случилось?"},
            {"start": 20.0, "end": 20.4, "word": "просто"},
            {"start": 20.4, "end": 20.8, "word": "говорим"},
            {"start": 30.0, "end": 30.4, "word": "Это"},
            {"start": 30.4, "end": 30.8, "word": "невозможно!"},
        ]
        hl = long_edits.find_highlights(words, 60.0, limit=4)
        self.assertGreaterEqual(len(hl), 1)
        self.assertTrue(any("?" in x["text"] or "!" in x["text"] for x in hl))
        self.assertTrue(all(0 <= x["time"] <= 60 for x in hl))


class FeedbackTests(unittest.TestCase):
    def test_feedback_learning_and_weights(self):
        from clipper import feedback

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(feedback, "FEEDBACK_PATH", Path(tmp) / "feedback.json"):
                before = feedback.selection_weights()
                entry = feedback.record_feedback("rec1", -1, ["mid_sentence", "boring"], {
                    "title": "Тест", "channel": "chan", "mode": "long",
                })
                self.assertEqual(entry["rating"], -1)
                after = feedback.selection_weights()
                self.assertGreater(after["sentence"], before["sentence"])
                self.assertGreater(after["filler"], before["filler"])
                self.assertGreater(after["hook"], before["hook"])
                self.assertEqual(feedback.feedback_map()["rec1"], -1)
                # Повторная оценка обновляет запись, а не плодит дубли.
                feedback.record_feedback("rec1", 1, ["good_hook"], {"title": "Тест"})
                self.assertEqual(len(feedback.load_feedback()), 1)
                self.assertEqual(feedback.feedback_map()["rec1"], 1)
                summary = feedback.feedback_summary()
                self.assertEqual(summary["up"], 1)
                self.assertEqual(summary["down"], 0)
                # Снятие оценки удаляет запись.
                feedback.record_feedback("rec1", 0, [])
                self.assertEqual(feedback.load_feedback(), [])

    def test_feedback_learns_from_moment_features(self):
        from clipper import feedback

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(feedback, "FEEDBACK_PATH", Path(tmp) / "feedback.json"):
                feedback.record_feedback("good1", 1, [], {
                    "title": "Хороший", "features": {
                        "hook": 1.0, "sentence": 1.0, "filler": 0.05,
                        "silence": 0.02, "density": 0.9, "chat": 0.8, "duration": 6.0,
                    },
                })
                feedback.record_feedback("bad1", -1, [], {
                    "title": "Плохой", "features": {
                        "hook": 0.0, "sentence": 0.0, "filler": 0.45,
                        "silence": 0.25, "density": 0.3, "chat": 0.1, "duration": 12.0,
                    },
                })
                w = feedback.selection_weights()
                self.assertGreater(w["hook"], 1.0)
                self.assertGreater(w["sentence"], 1.0)
                self.assertGreater(w["chat"], 1.0)
                self.assertGreater(w["filler"], 1.0)
                self.assertGreater(w["silence"], 1.0)
                self.assertGreater(w["length"], 1.0)
                entry = feedback.load_feedback()[1]
                self.assertEqual(entry["features"]["hook"], 0.0)
                self.assertEqual(entry["features"]["filler"], 0.45)

    def test_feedback_api_and_history_rating(self):
        import app as appmod
        from clipper import feedback, history

        with tempfile.TemporaryDirectory() as tmp:
            fb_path = Path(tmp) / "feedback.json"
            hist_path = Path(tmp) / "history.json"
            rec_dir = Path(tmp) / "output"
            rec_dir.mkdir()
            hist_path.write_text(json.dumps([{
                "id": "rec1", "title": "Ролик", "file": "chan/01.mp4", "channel": "chan", "mode": "long",
            }]), encoding="utf-8")
            client = appmod.app.test_client()
            with mock.patch.object(feedback, "FEEDBACK_PATH", fb_path), \
                    mock.patch.object(history, "HISTORY_PATH", hist_path), \
                    mock.patch.object(history, "OUTPUT_DIR", rec_dir), \
                    mock.patch.object(appmod, "OUTPUT_DIR", rec_dir):
                r = client.post("/api/feedback", json={
                    "record_id": "rec1", "rating": -1, "reasons": ["bad_hook"], "title": "Ролик", "mode": "long",
                })
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.get_json()["ok"])
                self.assertGreater(r.get_json()["feedback"]["weights"]["hook"], 1.0)
                listed = client.get("/api/history").get_json()["items"]
                self.assertEqual(listed[0]["rating"], -1)
                page = client.get("/")
                self.assertEqual(page.status_code, 200)
                js_resp = client.get("/static/app.js")
                try:
                    js = js_resp.get_data(as_text=True)
                finally:
                    js_resp.close()
                self.assertIn("buildRatingControls", js)
                self.assertIn("rating-reason", js)


class ReactionZoomTests(unittest.TestCase):
    def test_zoom_times_from_peaks_limits_and_filters(self):
        from clipper import audio_events

        peaks = [
            {"start": 1.0, "end": 2.0, "time": 1.5, "score": 0.9},
            {"start": 2.5, "end": 3.0, "time": 2.75, "score": 0.5},
            {"start": 10.0, "end": 11.0, "time": 10.5, "score": 0.7},
            {"start": 20.0, "end": 21.0, "time": 20.5, "score": 0.1},
        ]
        result = audio_events.zoom_times_from_peaks(peaks, 30.0, limit=3)
        self.assertEqual(result, [1.5, 10.5])

    def test_build_zoom_windows_merges_and_clamps(self):
        from clipper import editor

        windows = editor.build_zoom_windows([0.2, 1.5, 10.0], 12.0)
        self.assertEqual(len(windows), 2)
        self.assertAlmostEqual(windows[0][0], 0.0, delta=0.01)
        self.assertAlmostEqual(windows[0][1], 2.9, delta=0.01)
        self.assertAlmostEqual(windows[1][0], 9.3, delta=0.01)
        self.assertAlmostEqual(windows[1][1], 11.4, delta=0.01)
        self.assertEqual(editor.build_zoom_windows([], 12.0), [])

    def test_vertical_zoom_can_be_enabled_by_option(self):
        root = Path(__file__).resolve().parents[1]
        editor_src = (root / "clipper" / "editor.py").read_text(encoding="utf-8")
        self.assertIn("zoom_vertical", editor_src)
        self.assertIn("not vertical or zoom_vertical", editor_src)
        shorts_src = (root / "clipper" / "shorts.py").read_text(encoding="utf-8")
        self.assertIn("reaction_zoom", shorts_src)
        pipe_src = (root / "clipper" / "pipeline.py").read_text(encoding="utf-8")
        self.assertIn("zoom_vertical=zoom_vertical", pipe_src)
        tpl = (root / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-setting="reaction_zoom"', tpl)
        self.assertIn('data-setting="shorts_subtitles_style"', tpl)


class StreamStartFilterTests(unittest.TestCase):
    def test_detects_greeting_chat_and_speech(self):
        from clipper import stream_start

        chat = [
            {"t": float(i), "user": f"u{i}", "text": text}
            for i, text in enumerate([
                "привет", "здарова", "привет чат", "хай", "доброе утро",
                "ку", "hello", "с возвращением", "привет", "как дела",
            ])
        ]
        hit, info = stream_start.is_greeting_window(0, 40, 600, chat_messages=chat)
        self.assertTrue(hit, info)
        late, _ = stream_start.is_greeting_window(300, 340, 600, chat_messages=chat)
        self.assertFalse(late)

        greeting_words = [
            {"word": word, "start": i * 0.35, "end": i * 0.35 + 0.25}
            for i, word in enumerate("Привет чат как дела рад вас видеть".split())
        ]
        speech_hit, speech_info = stream_start.is_greeting_window(0, 20, 600, words=greeting_words)
        self.assertTrue(speech_hit, speech_info)

    def test_analyze_chat_skips_greeting_start(self):
        msgs = [
            {"t": float(i % 50), "user": f"greet{i}", "emotes": 0,
             "text": ["привет", "здарова", "доброе утро", "хай", "с возвращением"][i % 5]}
            for i in range(80)
        ]
        hype = ["АХАХАХА", "ору", "клип срочно", "ЖЕСТЬ", "ЧТО ЭТО БЫЛО", "топ"]
        for j in range(120):
            msgs.append({
                "t": 300.0 + (j % 36) * 0.5,
                "user": f"viewer{j % 40}",
                "text": hype[j % len(hype)],
                "emotes": 1 if j % 3 == 0 else 0,
            })
        res = analyze_chat(msgs, 600.0, {
            "clip_count": 1, "clip_min_sec": 25, "clip_max_sec": 40,
            "donation_mode": "cut",
        })
        moments = res["moments"]
        self.assertTrue(moments, res["warnings"])
        self.assertGreaterEqual(moments[0]["start"], 250.0)
        self.assertLessEqual(moments[0]["start"], 310.0)
        self.assertGreater(res["stats"].get("greeting_skipped", 0), 0)
        self.assertTrue(any("приветств" in w for w in res["warnings"]))

    def test_find_long_windows_skips_greeting_start(self):
        from clipper.chat_analyzer import find_long_windows

        msgs = [
            {"t": float(i % 55), "user": f"greet{i}", "emotes": 0,
             "text": ["привет", "здарова", "доброе утро", "хай"][i % 4]}
            for i in range(80)
        ]
        for t in range(500, 1100, 4):
            msgs.append({
                "t": float(t),
                "user": f"viewer{t % 20}",
                "text": "обсуждаем интересную историю" if t % 8 else "ахаха",
                "emotes": 0,
            })
        res = find_long_windows(msgs, 1200.0, {
            "long_minutes": 8, "long_count": 1, "donation_mode": "keep",
        })
        moments = res["moments"]
        self.assertTrue(moments, res["warnings"])
        for m in moments:
            self.assertGreater(m["start"], 200.0)
        self.assertGreater(res["stats"].get("greeting_skipped", 0), 0)
        self.assertTrue(any("приветств" in w for w in res["warnings"]))

    def test_pick_short_windows_skips_greeting(self):
        from clipper import shorts

        words = []
        for i, word in enumerate("Привет чат как дела рад вас видеть спасибо что зашли".split()):
            words.append({"word": word, "start": i * 0.5, "end": i * 0.5 + 0.4})
        phrase = "Что случилось? Он реально сделал это невозможное сегодня вечером в прямом эфире!".split()
        for i, word in enumerate(phrase * 4):
            t = 50.0 + i * 0.55
            words.append({"word": word, "start": t, "end": t + 0.45})
        wins = shorts.pick_short_windows(
            words, 120.0, count=1, window_sec=38.0, min_sec=24.0,
        )
        self.assertEqual(len(wins), 1)
        self.assertGreaterEqual(wins[0][0], 40.0)

    def test_greeting_speech_guard_with_shift(self):
        from clipper import pipeline

        words = [
            {"word": "Привет", "start": 10.2, "end": 10.5},
            {"word": "чат", "start": 10.6, "end": 10.9},
            {"word": "друзья", "start": 11.0, "end": 11.4},
        ]
        hit, info = pipeline._greeting_speech_info(words, 10.0, 500.0, 535.0, 1200.0)
        self.assertTrue(hit, info)
        not_hit, _ = pipeline._greeting_speech_info([], 10.0, 500.0, 535.0, 1200.0)
        self.assertFalse(not_hit)

    def test_greeting_warning_ui_hooks(self):
        root = Path(__file__).resolve().parents[1]
        js = (root / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("greeting_warning", js)
        self.assertIn("greeting-warning", js)
        pipe = (root / "clipper" / "pipeline.py").read_text(encoding="utf-8")
        self.assertIn("GreetingWindowRejected", pipe)


class CoverSttAutoEditTests(unittest.TestCase):
    def test_short_cover_title_and_metadata(self):
        from clipper import thumbnails, titles
        from clipper.profanity import ProfanityFilter

        pf = ProfanityFilter("")
        short = thumbnails._short_cover_title(
            "У тебя была студия 20 квадратных метров за 20 миллионов — lagoda1337",
            "lagoda1337",
        )
        self.assertLessEqual(len(short.split()), 4)
        self.assertLessEqual(len(short), 30)
        self.assertIn("20", short)
        self.assertEqual(
            thumbnails._short_cover_title("«ЗАЙДИ В ДОМ» — Stintik", "Stintik"),
            "ЗАЙДИ В ДОМ",
        )
        cover_title = titles.make_cover_title(
            "10 миллионов рублей рассчитывается за квартиру — lagoda1337", pf, 30,
        )
        self.assertTrue(cover_title)
        self.assertLessEqual(len(cover_title.split()), 4)
        self.assertLessEqual(len(cover_title), 30)

    def test_stt_filter_and_hotwords_without_touching_final_audio(self):
        from clipper import stt
        from clipper.config import normalize_settings

        self.assertIn("highpass", stt.STT_AUDIO_FILTER)
        self.assertIn("dynaudnorm", stt.STT_AUDIO_FILTER)
        self.assertEqual(normalize_settings({})["stt_hotwords"], "")
        self.assertEqual(
            normalize_settings({"stt_hotwords": "  Stintik, имба  "})["stt_hotwords"],
            "Stintik, имба",
        )
        fake_res = {"text": "ок", "words": []}
        with mock.patch.object(stt, "gpu_engine_installed", return_value=False), \
                mock.patch.object(stt, "_transcribe_cpu", return_value=fake_res) as cpu:
            stt.transcribe("dummy.mp4", device="auto", hotwords="Stintik")
        cpu.assert_called_once()
        self.assertEqual(cpu.call_args.kwargs.get("hotwords"), "Stintik")

    def test_parse_silences_and_snap_cuts(self):
        from clipper import audio_events, editor

        stderr = (
            "[silencedetect @ 0x1] silence_start: 1.3\n"
            "[silencedetect @ 0x1] silence_end: 4.7 | silence_duration: 3.4\n"
            "[silencedetect @ 0x1] silence_start: 8.0\n"
            "[silencedetect @ 0x1] silence_end: 9.2 | silence_duration: 1.2\n"
        )
        self.assertEqual(audio_events.parse_silencedetect(stderr), [(1.3, 4.7), (8.0, 9.2)])
        words = [
            {"start": 0.0, "end": 1.0, "word": "привет"},
            {"start": 5.0, "end": 6.0, "word": "пока"},
        ]
        keep = editor.build_keep_ranges(
            7.0, words, cut_pauses=True, pause_min=1.6,
            silences=[(1.3, 4.7)], min_total=1.0,
        )
        self.assertEqual(len(keep), 2)
        self.assertAlmostEqual(keep[0][1], 1.38, delta=0.03)
        self.assertAlmostEqual(keep[1][0], 4.62, delta=0.03)
        # Без данных о тишине остаётся прежний аккуратный запас вокруг слов.
        fallback = editor.build_keep_ranges(
            7.0, words, cut_pauses=True, pause_min=1.6,
            silences=[], min_total=1.0,
        )
        self.assertAlmostEqual(fallback[0][1], 1.18, delta=0.03)
        self.assertAlmostEqual(fallback[1][0], 4.82, delta=0.03)

    def test_stt_hotwords_field_in_settings_page(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-setting="stt_hotwords"', html)
        stt_src = (root / "clipper" / "stt.py").read_text(encoding="utf-8")
        self.assertIn("STT_AUDIO_FILTER", stt_src)
        self.assertIn("hotwords", stt_src)
        # Финальный звук не нормализуется: loudnorm в рендере не используется.
        editor_src = (root / "clipper" / "editor.py").read_text(encoding="utf-8")
        self.assertNotIn("loudnorm", editor_src)


class CoverCompositionV2Tests(unittest.TestCase):
    def test_reframe_without_webcam_and_portrait_fallback(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow не установлен")
        from clipper import thumbnails

        img = Image.new("RGB", (thumbnails.W, thumbnails.H), (40, 80, 120))
        draw = ImageDraw.Draw(img)
        draw.rectangle([10, 10, 160, 160], fill=(230, 180, 150))
        reframed = thumbnails._reframe_avoiding_webcam(img, (40, 30, 80, 80))
        self.assertEqual(reframed.size, (thumbnails.W, thumbnails.H))
        card = thumbnails._make_portrait_card(img, (40, 30, 80, 80))
        self.assertIsNotNone(card)
        self.assertEqual(card.mode, "RGBA")
        self.assertGreater(card.height, 360)

    def test_long_titles_follow_popular_formats(self):
        from clipper import titles
        from clipper.profanity import ProfanityFilter

        pf = ProfanityFilter("")
        reaction = titles.fallback_long_bundle({
            "channel": "stintik", "channel_display": "Stintik", "kind": "long",
            "game": "Just Chatting", "top_phrase": "", "duration_minutes": 12,
            "wpm": 110, "words_count": 900,
            "transcript": "Сейчас смотрим видео, называется «Гарри Поттер и философский камень». Гарри Поттер попал в Хогвартс!",
        }, pf)
        self.assertTrue(reaction["title"].startswith("STINTIK СМОТРИТ:"), reaction["title"])
        self.assertIn("Гарри Поттер", reaction["title"])
        self.assertIn("Гарри Поттер", reaction["source_query"])
        self.assertLessEqual(len(reaction["cover_title"].split()), 4)
        story = titles.fallback_long_bundle({
            "channel": "lagoda1337", "channel_display": "lagoda1337", "kind": "long",
            "game": "Just Chatting", "top_phrase": "", "duration_minutes": 20,
            "wpm": 112, "words_count": 1400,
            "transcript": "10 миллионов рублей рассчитывается за квартиру. У тебя была студия 20 квадратных метров за 20 миллионов.",
        }, pf)
        self.assertTrue(story["title"].startswith("«10 миллионов"), story["title"])
        self.assertIn("lagoda1337", story["title"])
        self.assertTrue(any("РАССКАЗАЛ" in v for v in story["title_variants"]), story["title_variants"])
        self.assertNotIn("История со стрима", story["title"])


class ShortsNoCoverTests(unittest.TestCase):
    def test_shorts_never_create_cover_images(self):
        from clipper import shorts

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "video.mp4"
            video.write_bytes(b"mp4")
            out_dir = root / "out"
            out_dir.mkdir()

            class Job:
                cancelled = False
                def set_progress(self, *args, **kwargs):
                    pass
                def log(self, *args, **kwargs):
                    pass

            settings = {
                "shorts_subtitles_style": "pop", "subtitles_enabled": False,
                "shorts_auto_crop": False, "encoder": "cpu", "make_shorts": True,
            }
            words = [{"start": 0.0, "end": 30.0, "word": "Привет"}]
            with mock.patch.object(shorts, "OUTPUT_DIR", root), \
                    mock.patch.object(shorts.editor, "probe_media", return_value={"duration": 30.0, "width": 1080, "height": 1920}), \
                    mock.patch.object(shorts.audio_events, "analyze_audio_energy", return_value=[]), \
                    mock.patch.object(shorts, "pick_short_windows", return_value=[(0.0, 30.0)]), \
                    mock.patch.object(shorts.editor, "render_keep_ranges") as render, \
                    mock.patch.object(shorts.editor, "make_thumbnail") as make_thumb:
                items = shorts.generate_shorts(
                    Job(), settings, video, out_dir, "Тест",
                    words, mock.Mock(), total_duration=30.0, count=1,
                    subtitles_enabled=False, log=lambda *a, **k: None,
                )
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].get("preview"), "")
            self.assertTrue(render.called)
            make_thumb.assert_not_called()
            jpgs = list((out_dir / "shorts").glob("*.jpg")) if (out_dir / "shorts").is_dir() else []
            self.assertEqual(jpgs, [])


class IntroAndMusicFilterTests(unittest.TestCase):
    def test_analyze_chat_skips_intro_zone_and_fills_requested_count(self):
        from clipper.chat_analyzer import analyze_chat

        msgs = []
        # Яркий, но бесполезный чат в стартовой зоне (приветствие/заставка).
        for i in range(0, 180):
            msgs.append({"t": float(i), "user": f"start{i % 15}", "text": "ахаха", "emotes": 1})
        # Спокойная активность после стартовой зоны.
        for i in range(190, 760, 2):
            msgs.append({
                "t": float(i), "user": f"v{i % 20}",
                "text": "норм" if i % 6 else "ахаха", "emotes": 0,
            })
        res = analyze_chat(msgs, 760.0, {
            "clip_count": 10, "clip_min_sec": 25, "clip_max_sec": 55,
            "donation_mode": "cut", "keep_interesting": False,
        })
        self.assertEqual(len(res["moments"]), 10, res["warnings"])
        for m in res["moments"]:
            self.assertGreaterEqual(m["start"], 180.0)
        self.assertGreaterEqual(res["stats"]["intro_skipped"], 1)
        self.assertGreaterEqual(res["stats"]["fallback_count"], 1)
        self.assertTrue(any("стартов" in w for w in res["warnings"]))

    def test_low_speech_music_rejected_but_normal_speech_passes(self):
        from clipper import pipeline

        music_words = [
            {"start": 43.64, "end": 43.69, "word": "У"},
            {"start": 43.69, "end": 43.92, "word": "меня"},
            {"start": 44.21, "end": 44.48, "word": "такое"},
            {"start": 46.3, "end": 46.88, "word": "лицо"},
        ]
        hit, info = pipeline._low_speech_info(music_words, 55.0, "У меня такое лицо")
        self.assertTrue(hit, info)
        normal = [
            {"start": i * 0.4, "end": i * 0.4 + 0.3, "word": "слово"}
            for i in range(100)
        ]
        miss, info2 = pipeline._low_speech_info(normal, 55.0, "нормальная речь")
        self.assertFalse(miss, info2)
        self.assertLess(info["wps"], 0.3)


class PipelineLongModeOrderTests(unittest.TestCase):
    def test_long_mode_is_defined_before_first_use(self):
        root = Path(__file__).resolve().parents[1]
        src = (root / "clipper" / "pipeline.py").read_text(encoding="utf-8")
        assign = src.index('long_mode = bool(ctx.get("long_mode"))')
        first_use = src.index('elif long_mode and settings.get("long_zoom"')
        self.assertLess(assign, first_use)


class LongSubtitlesUiTests(unittest.TestCase):
    def test_long_mode_disables_auto_subtitles_by_default(self):
        root = Path(__file__).resolve().parents[1]
        js = (root / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function applyModeSubtitlesDefault()", js)
        self.assertIn('if (state.mode === "long")', js)
        self.assertIn('state.mode === "long" ? false : !!s.subtitles_enabled', js)


class UpgradeFromClaudeTests(unittest.TestCase):
    def test_wrap_never_leaves_preposition_at_line_end(self):
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError:
            self.skipTest("Pillow не установлен")
        from clipper import thumbnails

        font_path = thumbnails._find_font(thumbnails._TITLE_FONT_FILES)
        try:
            font = ImageFont.truetype(font_path, 56)
        except OSError:
            self.skipTest("в CI нет TrueType-шрифта для проверки переносов")
        draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
        full_width = draw.textlength("ЗАЙДИ В ДОМ", font=font)
        # Ширина, при которой «ЗАЙДИ В» уже влезает, а целиком строка — нет.
        width = full_width * 0.78
        lines = thumbnails._wrap_text(draw, "ЗАЙДИ В ДОМ", font, width)
        self.assertEqual(len(lines), 2)
        self.assertFalse(lines[0].lower().split()[-1] in thumbnails._LINE_TAIL_STOPWORDS, lines)

    def test_block_digest_preserves_middle_climax(self):
        from clipper import titles

        filler = "Обычная речь про игру и планы на вечер, без важных событий. " * 150
        climax = " И тут он внезапно признался: 777 тысяч рублей ушли на студию! "
        text = filler + climax + filler
        digest = titles._sample_transcript(text, limit=5200)
        self.assertLessEqual(len(digest), 5200)
        self.assertIn("777", digest)
        self.assertIn("студию", digest)

    def test_title_fact_check_rejects_invented_amount(self):
        from clipper import titles

        transcript = "У тебя была студия за 20 тысяч рублей, а он говорит про 10 миллионов."
        self.assertTrue(titles._title_facts_supported("10 миллионов рублей — стример", transcript))
        self.assertFalse(titles._title_facts_supported("1 миллиард рублей — стример", transcript))
        self.assertTrue(titles._title_facts_supported("Скандальный разговор без цифр", transcript))
        # Цифра в имени канала не считается выдуманным фактом.
        self.assertTrue(titles._title_facts_supported("5OPKA СМОТРИТ: разговор", transcript, "5opka"))

    def test_long_window_audio_peaks_and_chat_laughter_are_used(self):
        from clipper import chat_analyzer

        msgs = []
        for base in (0.0, 600.0):
            for i in range(0, 480, 2):
                msgs.append({"t": base + i, "user": f"u{i % 20}", "text": "обсуждаем", "emotes": 0})
        msgs.sort(key=lambda m: m["t"])
        res = chat_analyzer.find_long_windows(
            msgs, 1200.0,
            {"long_minutes": 8, "long_count": 1, "donation_mode": "keep",
             "audio_peaks": [{"start": 820.0, "end": 830.0, "score": 1.0}]},
        )
        moments = res["moments"]
        self.assertEqual(len(moments), 1)
        # Окно с громкой реакцией должно выиграть у равного по чату.
        self.assertLessEqual(moments[0]["start"], 600.0)
        self.assertGreaterEqual(moments[0]["start"], 100.0)
        self.assertTrue(any("звуков" in r for r in moments[0]["reasons"]), moments[0]["reasons"])

    def test_strip_browser_chrome_keeps_bright_game_sky_and_crops_dark_bar(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow не установлен")
        from clipper import thumbnails

        sky = Image.new("RGB", (1280, 720), (105, 170, 235))
        ImageDraw.Draw(sky).rectangle([0, 0, 1280, 60], fill=(120, 185, 240))
        self.assertIs(thumbnails._strip_browser_chrome(sky), sky)

        shot = Image.new("RGB", (1280, 720), (190, 90, 60))
        ImageDraw.Draw(shot).rectangle([0, 0, 1280, 30], fill=(35, 35, 45))
        cropped = thumbnails._strip_browser_chrome(shot)
        self.assertIsNot(cropped, shot)
        self.assertEqual(cropped.size, (1280, 720))

    def test_right_panel_composition(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow не установлен")
        from clipper import thumbnails

        bg = Image.new("RGB", (1280, 720), (40, 100, 150))
        out = thumbnails._compose_right_panel(bg.convert("RGBA"), bg)
        self.assertEqual(out.size, (1280, 720))
        self.assertEqual(out.mode, "RGBA")
        self.assertNotEqual(out.getpixel((1100, 360))[:3], bg.getpixel((1100, 360)))

    def test_long_reference_eval_uses_chat_windows(self):
        from clipper import eval_selection

        msgs = [
            {"t": float(i), "user": f"u{i % 20}", "text": "обсуждаем", "emotes": 0}
            for i in range(0, 480, 2)
        ]
        res = eval_selection.evaluate_set({
            "name": "longref", "kind": "long", "duration": 480.0,
            "expected": [[0.0, 480.0]], "messages": msgs,
            "options": {"long_minutes": 8, "long_count": 1, "donation_mode": "keep"},
        })
        self.assertEqual(res["words_source"], "long_chat")
        self.assertGreaterEqual(res["recall"], 0.9)
        self.assertTrue(res["predicted"])

    def test_long_cleanup_does_not_cut_audio_without_real_silence(self):
        from clipper import long_edits

        words = []
        for start in (0.0, 10.0, 20.0, 400.0):
            for i in range(20):
                words.append({"start": start + i * 0.4, "end": start + i * 0.4 + 0.3, "word": "речь"})
        keep = [(0.0, 1000.0)]
        # Игровой звук без тишины: разрыв между словами резать нельзя.
        same, info = long_edits.plan_long_cleanup(
            words, keep, 1000.0, min_final=480.0, silence_ranges=[],
        )
        self.assertEqual(info["silences"], 0)
        self.assertEqual(info["removed_sec"], 0.0)
        self.assertEqual(same, keep)
        # А если это подтверждённая тишина — разрыв можно вырезать.
        cut, info2 = long_edits.plan_long_cleanup(
            words, keep, 1000.0, min_final=480.0,
            silence_ranges=[(30.0, 390.0)],
        )
        self.assertGreaterEqual(info2["silences"], 1)
        self.assertGreater(info2["removed_sec"], 100.0)


class NewFeatureTests(unittest.TestCase):
    def test_cover_theme_queries_and_local_asset(self):
        from clipper import cover_themes

        q = cover_themes.theme_queries("Just Chatting", "смотрю фильм")
        self.assertTrue(q)
        self.assertLessEqual(len(q), 4)
        self.assertEqual(len(q), len(set(q)))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "default").mkdir()
            asset = root / "default" / "theme.jpg"
            asset.write_bytes(b"fake")
            with mock.patch.object(cover_themes, "LOCAL_DIR", root):
                got = cover_themes.find_theme_image("Неизвестная игра", "тест", allow_network=False)
            self.assertEqual(got, asset)

    def test_watchlist_add_and_check_new_vods(self):
        from clipper import watchlist

        with tempfile.TemporaryDirectory() as td:
            wp = Path(td) / "watch.json"
            with mock.patch.object(watchlist, "WATCH_PATH", wp):
                items = watchlist.add_channel("https://twitch.tv/Stintik")
                self.assertEqual([x["channel"] for x in items], ["stintik"])
                watchlist.add_channel("stintik")
                self.assertEqual(len(watchlist.load_watch()), 1)

                class FakeGQL:
                    def __init__(self, *a, **k):
                        pass

                    def get_videos(self, login, first=5):
                        return [{"id": "2", "title": "second", "length_seconds": 10, "created_at": "", "game": ""}]

                with mock.patch.object(watchlist, "TwitchGQL", FakeGQL):
                    checked = watchlist.check_channels()
                    self.assertEqual(checked[0]["known_ids"], ["2"])
                    self.assertEqual(checked[0]["new_vods"], [])

                class FakeGQL2(FakeGQL):
                    def get_videos(self, login, first=5):
                        return [
                            {"id": "3", "title": "third", "length_seconds": 10, "created_at": "", "game": ""},
                            {"id": "2", "title": "second", "length_seconds": 10, "created_at": "", "game": ""},
                        ]

                with mock.patch.object(watchlist, "TwitchGQL", FakeGQL2):
                    checked = watchlist.check_channels()
                self.assertEqual([v["id"] for v in checked[0]["new_vods"]], ["3"])
                self.assertEqual(watchlist.remove_channel("stintik"), [])

    def test_candidate_moments_have_reasons_and_api(self):
        from clipper import pipeline
        import app as appmod

        meta = {
            "video_id": "1", "duration": 100.0, "creator_login": "chan",
            "creator_name": "Chan", "game": "Dota 2", "source_title": "VOD",
            "source_url": "https://www.twitch.tv/videos/1", "created_at": "",
        }
        analysis = {
            "moments": [{
                "start": 10.0, "end": 40.0, "score": 42.0, "reasons": ["пик чата"],
                "top_phrase": "вау", "top_words": ["вау"], "msgs": 12, "unique_users": 5,
            }],
            "warnings": [],
        }
        settings = {
            "clip_count": 5, "clip_min_sec": 25, "clip_max_sec": 55,
            "donation_mode": "cut", "donation_keep_interesting": True,
        }
        with mock.patch.object(pipeline, "TwitchGQL"), \
                mock.patch.object(pipeline, "_resolve_vod_meta", return_value=meta), \
                mock.patch.object(pipeline, "_fetch_chat", return_value=[]), \
                mock.patch.object(pipeline, "analyze_chat", return_value=analysis):
            res = pipeline.analyze_candidate_moments(settings, channel="chan")
        self.assertEqual(res["candidates"][0]["start"], 10.0)
        self.assertIn("пик чата", res["candidates"][0]["reasons"])
        self.assertIn("weights", res)

        with mock.patch.object(appmod.pipeline, "analyze_candidate_moments", return_value={"video_id": "1", "candidates": [{"start": 1.0, "end": 30.0}]}):
            resp = appmod.app.test_client().post("/api/candidates", json={"channel": "chan"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["candidates"][0]["start"], 1.0)


class QualityUpgradeTests(unittest.TestCase):
    def test_extended_profanity_obfuscation_and_mask_idempotency(self):
        from clipper.profanity import ProfanityFilter

        pf = ProfanityFilter("")
        for word in ("бл**ть", "п**здец", "с у к а", "б л я т ь", "х y й", "бл\u200bять", "падла"):
            self.assertTrue(pf.word_matches(word), word)
        for word in ("хлеб", "сукно", "учебник", "херувим", "хутор", "похудел", "а б в"):
            self.assertFalse(pf.word_matches(word), word)
        masked = pf.mask("ну бл**ть и с у к а тут")
        self.assertNotIn("бл**ть", masked)
        self.assertNotIn("с у к а", masked)
        self.assertFalse(pf.contains(masked), masked)

    def test_stt_prompt_merge_and_postprocess(self):
        from clipper import stt

        prompt = stt.build_stt_prompt("Stintik, имба", "Dota 2", "Разбор матча Dota 2")
        self.assertIn("Stintik", prompt)
        self.assertIn("Dota 2", prompt)
        res = stt.postprocess_transcript({
            "text": "да да да да да да",
            "words": [{"start": 1.0, "end": 0.0, "word": "да"}] * 6 + [{"start": 2.0, "end": 2.0, "word": "привет"}],
            "duration": 5.0,
        })
        self.assertEqual(res["text"], "да")
        self.assertLessEqual(len([w for w in res["words"] if w["word"] == "да"]), 2)
        self.assertTrue(all(w["end"] > w["start"] for w in res["words"]))
        self.assertLessEqual(res["words"][-1]["end"], 5.0)

    def test_selection_adds_laugh_duplicate_and_burst_reasons(self):
        res = analyze_chat(
            AnalyzerTests.make_messages(), 600.0,
            {"clip_count": 1, "clip_min_sec": 25, "clip_max_sec": 40, "donation_mode": "cut"},
        )
        self.assertTrue(res["moments"])
        reasons = " ".join(res["moments"][0]["reasons"])
        self.assertIn("смех в чате", reasons)
        self.assertIn("массовый повтор", reasons)

    def test_audio_local_peak_above_adaptive_background(self):
        from clipper import audio_events

        rms = [(i * 0.5 + 0.25, 100.0) for i in range(60)]
        rms[20] = (rms[20][0], 200.0)
        for i in range(40, 46):
            rms[i] = (rms[i][0], 500.0)
        peaks = audio_events.detect_peaks_from_rms(rms)
        self.assertTrue(peaks)
        self.assertTrue(any(pk["start"] <= rms[20][0] <= pk["end"] for pk in peaks), peaks)


if __name__ == "__main__":
    unittest.main(verbosity=2)
