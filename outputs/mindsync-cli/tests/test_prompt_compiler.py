import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from mindsync_prompt_compiler import (
    CelebrityReferenceConfig,
    CompilerError,
    CompilationProposal,
    DEFAULT_PERFORMANCE_STYLE,
    OpenAICompilerRunner,
    PerformanceAnnotation,
    PerformanceProposal,
    PromptCompiler,
    ReferenceAssets,
    ScriptCompileRequest,
    SemanticSegment,
    choose_duration,
    deterministic_segment_texts,
    effective_pronunciation_units,
    apply_pronunciation_replacements,
    validate_reference_config,
)


FIRST_SEGMENT = "第一段口播内容保持自然清楚完整连贯并且具有真实交流感。"
SECOND_SEGMENT = "第二段口播内容语气沉稳节奏清晰动作自然并保持真实交流感。"
BASE_SCRIPT = FIRST_SEGMENT + SECOND_SEGMENT
VALID_SINGLE_SCRIPT = "这是一段用于验证接口和素材路径的完整真人口播测试文案。"


class FakeRunner:
    def __init__(self, proposal=None):
        self.proposal = proposal

    def __call__(self, *, segments, celebrity, ip_style, speech_rate, prompt_hint):
        if self.proposal is not None:
            return self.proposal
        return PerformanceProposal(
            annotations=[
                PerformanceAnnotation(
                    index=index,
                    tone="热情自然" if index == 1 else "重点强调",
                    performance_state="自然口播" if index == 1 else "自然强调",
                    actions=["轻微点头", "自然眨眼"],
                    risk_flags=[] if index == 1 else ["促销行动"],
                )
                for index, _text in enumerate(segments, start=1)
            ]
        )


class EchoRunner:
    def __call__(self, *, segments, celebrity, ip_style, speech_rate, prompt_hint):
        return PerformanceProposal(
            annotations=[
                PerformanceAnnotation(
                    index=index,
                    actions=["轻微点头", "自然眨眼"],
                )
                for index, _text in enumerate(segments, start=1)
            ]
        )


class CountingRunner(EchoRunner):
    def __init__(self):
        self.calls = 0

    def __call__(self, *, segments, celebrity, ip_style, speech_rate, prompt_hint):
        self.calls += 1
        return super().__call__(
            segments=segments,
            celebrity=celebrity,
            ip_style=ip_style,
            speech_rate=speech_rate,
            prompt_hint=prompt_hint,
        )


class ManySegmentRunner:
    def __call__(self, *, segments, celebrity, ip_style, speech_rate, prompt_hint):
        return PerformanceProposal(
            annotations=[
                PerformanceAnnotation(
                    index=index,
                    actions=["轻微点头", "自然眨眼"],
                )
                for index, _text in enumerate(segments, start=1)
            ]
        )


class BlockingOpenAIRunner(OpenAICompilerRunner):
    def __init__(self):
        super().__init__(api_key="test-key", model="gemini-test", reasoning_effort="low")
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self, *, segments, celebrity, ip_style, speech_rate, prompt_hint):
        self.started.set()
        self.release.wait(timeout=2)
        return PerformanceProposal(
            annotations=[
                PerformanceAnnotation(
                    index=index,
                    tone="模型精炼语气",
                    performance_state="模型精炼状态",
                    actions=["轻微点头", "自然摊手"],
                )
                for index, _text in enumerate(segments, start=1)
            ]
        )


class PromptCompilerTests(unittest.TestCase):
    def request(self, **overrides):
        payload = {
            "script": BASE_SCRIPT,
            "celebrity": "测试人物",
            "ip_style": "沉稳自然、有真实交流感",
            "reference_mode": "image",
            "reference_assets": {
                "base_image": "@图片1",
                "face_image": "@图片2",
                "motion_video": None,
                "voice_audio": "@音频1",
            },
        }
        payload.update(overrides)
        return ScriptCompileRequest(**payload)

    def test_image_mode_injects_only_static_reference(self):
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=FakeRunner()).compile(self.request())
        self.assertEqual(result.reference_mode, "image")
        self.assertTrue(all("@图片2是@图片1人物五官和自然表情的静态参考。" in item.prompt for item in result.segments))
        self.assertTrue(all("@视频1" not in item.prompt for item in result.segments))
        self.assertTrue(all("@图片1" in item.prompt and "@音频1" in item.prompt for item in result.segments))

    def test_deterministic_segments_keep_comma_clause_after_newline_together(self):
        script = (
            "开机，扫码，打开APP，就能轻松查看监控画面。\n"
            "流量不花一分钱 内存卡不花一分钱\n"
            "400W像素 2k高清画质 100度宽广角镜头\n"
            "想看哪里就看哪里\n"
            "还支持双向语音对讲\n"
            "AI人形检测 有陌生人进入监控区域能发出高分贝的警戒声\n"
            "支持夜彩模式， 画面是彩色的，\n"
            "卡内可以免费看回放，现在来直播间还有神秘惊喜，赶紧来看看。"
        )
        segments = deterministic_segment_texts(
            script,
            model="Seedance 2.0 Fast",
            speech_rate=6.0,
        )
        self.assertEqual("".join(segments), script)
        self.assertFalse(
            any(segment.rstrip().endswith("支持夜彩模式，") for segment in segments)
        )
        self.assertTrue(
            any("支持夜彩模式， 画面是彩色的" in segment for segment in segments)
        )

    def test_approved_pronunciation_replacements_change_only_spoken_text(self):
        script = "来看这款德施曼B10，送你一张32G内存卡，现在赶紧下单。"
        request = self.request(
            script=script,
            pronunciation_replacements={"B10": "B幺零", "32G": "三十二G"},
        )
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=EchoRunner()).compile(request)
        self.assertEqual(result.source_script, script)
        self.assertTrue(result.source_verification.exact_match)
        self.assertEqual(result.segments[0].source_text, script)
        self.assertEqual(
            result.segments[0].spoken_text,
            "来看这款德施曼B幺零，送你一张三十二G内存卡，现在赶紧下单。",
        )
        self.assertIn("德施曼B幺零", result.segments[0].prompt)
        self.assertIn("三十二G内存卡", result.segments[0].prompt)
        self.assertNotIn("德施曼B10", result.segments[0].prompt)

    def test_pronunciation_replacement_source_must_exist(self):
        request = self.request(pronunciation_replacements={"不存在": "新读法"})
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(CompilerError) as raised:
                PromptCompiler(Path(temp), runner=FakeRunner()).compile(request)
        self.assertEqual(raised.exception.code, "PRONUNCIATION_SOURCE_NOT_FOUND")

    def test_pronunciation_replacements_do_not_cascade(self):
        self.assertEqual(
            apply_pronunciation_replacements("AB", {"A": "B", "B": "C"}),
            "BC",
        )

    def test_video_mode_injects_only_motion_reference(self):
        request = self.request(
            reference_mode="video",
            reference_assets={
                "base_image": "@图片1",
                "face_image": None,
                "motion_video": "@视频1",
                "voice_audio": "@音频1",
            },
        )
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=FakeRunner()).compile(request)
        self.assertTrue(all("@视频1是@图片1人物五官、头部动态和自然表情的动态参考。" in item.prompt for item in result.segments))
        self.assertTrue(all("@图片2" not in item.prompt for item in result.segments))

    def test_prompt_is_concise_and_does_not_render_internal_risk_analysis(self):
        request = self.request(
            reference_mode="video",
            reference_assets={
                "base_image": "@图片1",
                "face_image": None,
                "motion_video": "@视频1",
                "voice_audio": "@音频1",
            },
            prompt_hint="中秋礼盒健康口播，适合长辈送礼场景",
        )
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=FakeRunner()).compile(request)
        for item in result.segments:
            self.assertIn("只能出现@图片1已有的人物、物品和背景", item.prompt)
            self.assertNotIn("风险", item.prompt)
            self.assertNotIn("夸张承诺", item.prompt)
            self.assertNotIn("画面要求", item.prompt)
            self.assertNotIn("仅在当前台词命中风险时", item.prompt)

    def test_none_mode_has_no_auxiliary_reference(self):
        request = self.request(
            reference_mode="none",
            reference_assets={"base_image": "@图片1", "face_image": None, "motion_video": None, "voice_audio": "@音频1"},
        )
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=FakeRunner()).compile(request)
        self.assertTrue(all("@图片2" not in item.prompt and "@视频1" not in item.prompt for item in result.segments))

    def test_repeated_semantic_input_uses_local_cache(self):
        runner = CountingRunner()
        with tempfile.TemporaryDirectory() as temp:
            compiler = PromptCompiler(Path(temp), runner=runner)
            first = compiler.compile(self.request(reference_mode="none", reference_assets={"base_image": "@图片1", "face_image": None, "motion_video": None, "voice_audio": "@音频1"}))
            second = compiler.compile(self.request(reference_mode="none", reference_assets={"base_image": "@图片1", "face_image": None, "motion_video": None, "voice_audio": "@音频1"}))
        self.assertEqual(runner.calls, 1)
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(first.segments[0].prompt, second.segments[0].prompt)

    def test_openai_background_semantics_does_not_block_first_compile(self):
        runner = BlockingOpenAIRunner()
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            "os.environ", {"MINDSYNC_PROMPT_BACKGROUND_SEMANTICS": "1"}, clear=False
        ):
            compiler = PromptCompiler(Path(temp), runner=runner)
            started = time.perf_counter()
            first = compiler.compile(self.request())
            elapsed = time.perf_counter() - started
            self.assertLess(elapsed, 0.5)
            self.assertEqual(first.timings_ms["semantic_background_pending"], 1.0)
            self.assertTrue(runner.started.wait(timeout=0.5))
            runner.release.set()
            cache_root = Path(temp) / "semantic-cache"
            deadline = time.time() + 2
            while time.time() < deadline and not list(cache_root.glob("*.json")):
                time.sleep(0.01)
            second = compiler.compile(self.request())
        self.assertEqual(second.timings_ms["semantic_cache_hit"], 1.0)
        self.assertIn("模型精炼语气", second.segments[0].prompt)

    def test_local_segmenter_uses_minimum_legal_clip_count(self):
        script = "口播内容很长需要保持完整语义和连续表演。" * 10
        request = self.request(
            script=script,
            reference_mode="none",
            reference_assets={
                "base_image": "@图片1",
                "face_image": None,
                "motion_video": None,
                "voice_audio": "@音频1",
            },
        )
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=ManySegmentRunner()).compile(request)
        self.assertEqual(len(result.segments), 3)
        self.assertEqual("".join(item.source_text for item in result.segments), script)
        self.assertTrue(all(4 <= item.duration_seconds <= 15 for item in result.segments))

    def test_missing_mode_stops_before_runner(self):
        with self.assertRaisesRegex(CompilerError, "reference_mode"):
            validate_reference_config(None, ReferenceAssets(face_image="@图片2"))

    def test_openai_runner_reads_compatible_endpoint_and_reasoning_from_environment(self):
        with patch.dict(
            "os.environ",
            {
                "OPENAI_API_KEY": "test-key",
                "OPENAI_BASE_URL": "https://example.invalid/v1",
                "OPENAI_MODEL": "compatible-model",
                "OPENAI_REASONING_EFFORT": "high",
            },
            clear=False,
        ):
            runner = OpenAICompilerRunner()

        self.assertEqual(runner.api_key, "test-key")
        self.assertEqual(runner.base_url, "https://example.invalid/v1")
        self.assertEqual(runner.model, "compatible-model")
        self.assertEqual(runner.reasoning_effort, "high")

    def test_openai_runner_rejects_invalid_reasoning_effort(self):
        with self.assertRaisesRegex(CompilerError, "OPENAI_REASONING_EFFORT"):
            OpenAICompilerRunner(api_key="test-key", reasoning_effort="fastest")

    def test_effective_pronunciation_units_ignore_punctuation_and_expand_measurements(self):
        self.assertEqual(effective_pronunciation_units("其实，健康。"), 4)
        self.assertEqual(effective_pronunciation_units("450g"), 5)
        self.assertEqual(effective_pronunciation_units("3.5kg"), 5)
        self.assertEqual(effective_pronunciation_units("2026年"), 5)
        self.assertEqual(effective_pronunciation_units(">90%"), 7)
        self.assertEqual(effective_pronunciation_units("5200mAh"), 7)

    def test_custom_speech_rate_changes_duration_without_entering_prompt(self):
        script = "健康" * 30
        self.assertEqual(choose_duration(script, "Seedance 2.0 Fast", None, 6.0), 10)
        self.assertEqual(choose_duration(script, "Seedance 2.0 Fast", None, 5.0), 12)
        request = self.request(
            script=script,
            speech_rate=5.0,
            reference_mode="none",
            reference_assets={
                "base_image": "@图片1",
                "face_image": None,
                "motion_video": None,
                "voice_audio": "@音频1",
            },
        )
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=EchoRunner()).compile(request)
        self.assertEqual(result.speech_rate, 5.0)
        self.assertNotIn("5.0", result.segments[0].prompt)

    def test_compilation_emits_timing_cut_and_exact_source_report(self):
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=FakeRunner()).compile(self.request())
        self.assertEqual(result.original_visible_characters, len(BASE_SCRIPT))
        self.assertEqual(result.pronunciation_units, 53)
        self.assertEqual(result.theoretical_minimum_generations, 1)
        self.assertEqual(result.actual_generations, len(result.segments))
        self.assertEqual(
            result.original_generation_total_seconds,
            sum(segment.duration_seconds for segment in result.segments),
        )
        self.assertTrue(result.source_verification.exact_match)
        self.assertFalse(result.source_verification.added_content)
        self.assertFalse(result.source_verification.omitted_content)
        self.assertTrue(all(segment.buffer_seconds <= 1 for segment in result.segments))
        self.assertTrue(all(segment.cut_reason for segment in result.segments))

    def test_production_labels_are_not_spoken(self):
        request = self.request(
            script=f"口播1：{VALID_SINGLE_SCRIPT}【动作：点头】",
            reference_mode="none",
            reference_assets={
                "base_image": "@图片1",
                "face_image": None,
                "motion_video": None,
                "voice_audio": "@音频1",
            },
        )
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=EchoRunner()).compile(request)
        self.assertEqual(result.source_script, VALID_SINGLE_SCRIPT)
        self.assertIn(VALID_SINGLE_SCRIPT, result.segments[0].prompt)
        self.assertNotIn("口播1：", result.segments[0].prompt)
        self.assertNotIn("动作：点头", result.segments[0].prompt)

    def test_conditional_restrictions_only_render_when_triggered(self):
        script = "点击下方链接赶紧抢这两罐产品，再送三盒赠品，现在可以直接冲泡饮用。"
        proposal = PerformanceProposal(
            annotations=[
                PerformanceAnnotation(
                    index=1,
                    tone="逐步增强，结尾有力收束",
                    performance_state="有交流感的促销提醒",
                    actions=["开放手掌", "轻微点头"],
                    risk_flags=["引导性台词", "促销行动", "密集数量", "产品操作"],
                )
            ]
        )
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=FakeRunner(proposal)).compile(
                self.request(script=script)
            )
        prompt = result.segments[0].prompt
        self.assertIn("不模拟点击或操作手机", prompt)
        self.assertIn("促销行动只用语气增强", prompt)
        self.assertIn("不比出具体手指数目", prompt)
        self.assertIn("若@图片1中没有对应产品或道具", prompt)
        self.assertNotIn("地点只进行口播", prompt)

    def test_short_fragment_stops_when_buffer_would_exceed_one_second(self):
        request = self.request(
            script="太短。",
            reference_mode="none",
            reference_assets={
                "base_image": "@图片1",
                "face_image": None,
                "motion_video": None,
                "voice_audio": "@音频1",
            },
        )
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(CompilerError) as raised:
                PromptCompiler(Path(temp), runner=EchoRunner()).compile(request)
        self.assertEqual(raised.exception.code, "SEGMENT_BUFFER_EXCEEDED")

    def test_performance_style_defaults_to_generic_enthusiasm(self):
        payload = self.request().model_dump()
        payload.pop("ip_style")
        request = ScriptCompileRequest(**payload)
        self.assertEqual(request.ip_style, DEFAULT_PERFORMANCE_STYLE)
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=FakeRunner()).compile(request)
        self.assertTrue(
            all(
                f"整体口播状态：{DEFAULT_PERFORMANCE_STYLE}" in segment.prompt
                for segment in result.segments
            )
        )

    def test_performance_style_cannot_depend_on_previous_segment(self):
        with self.assertRaisesRegex(ValueError, "previous segment"):
            self.request(ip_style="延续上一段的沉稳语气")

    def test_duration_uses_default_6_point_0_pronunciation_units_per_second(self):
        segments = [
            "其实长辈过节最想要的，不是多贵重的礼物，而是实实在在的健康和贴心。",
            "中秋别再送普通的水果饮品，选燕之坊黑八珍礼盒，把健康送到长辈身边。",
            "礼盒内含三大罐450g足量正装，精选黑芝麻、黑米、黑豆、黑藜麦搭配枸杞、桑葚等天然食材，配料干净纯粹，无多余添加剂，温和滋养不挑体质。",
            "超细研磨粉质细腻软糯，无需复杂操作，热水冲泡即食，送长辈送亲戚送领导这一大盒也才这个价，趁现在链接还能拍，赶紧节前都囤上。",
        ]
        self.assertEqual(
            [choose_duration(segment, "Seedance 2.0 Fast", None) for segment in segments],
            [5, 5, 10, 10],
        )

    def test_invalid_asset_type_stops(self):
        with self.assertRaisesRegex(CompilerError, "unsupported file type"):
            validate_reference_config("image", ReferenceAssets(face_image="face.mp4"))

    def test_task_override_wins_over_celebrity_default(self):
        request = self.request(
            reference_mode="video",
            reference_assets={"base_image": "@图片1", "face_image": None, "motion_video": "@视频1", "voice_audio": "@音频1"},
            celebrity_default={
                "celebrity": "测试人物",
                "reference_mode": "image",
                "reference_assets": {"base_image": "@图片1", "face_image": "@图片2", "motion_video": None, "voice_audio": "@音频1"},
            },
        )
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=FakeRunner()).compile(request)
        self.assertEqual(result.reference_mode, "video")

    def test_model_must_return_one_annotation_per_local_segment(self):
        proposal = PerformanceProposal(
            annotations=[
                PerformanceAnnotation(index=2, actions=["点头", "眨眼"])
            ]
        )
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(CompilerError, "exactly one ordered annotation"):
                PromptCompiler(Path(temp), runner=FakeRunner(proposal)).compile(self.request())

    def test_local_segmenter_preserves_exact_source_whitespace(self):
        script = f"{FIRST_SEGMENT} \n{SECOND_SEGMENT}"
        with tempfile.TemporaryDirectory() as temp:
            result = PromptCompiler(Path(temp), runner=EchoRunner()).compile(
                self.request(script=script)
            )
        self.assertEqual("".join(item.source_text for item in result.segments), script)

    def test_api_compiles_and_persists_review_only_result(self):
        from fastapi.testclient import TestClient
        import mindsync_bridge

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = mindsync_bridge.BridgeSettings(
                cli_path=root / "bin" / "mindsync",
                profile_path=root / "profile",
                state_path=root / "state" / "jobs.sqlite3",
                input_root=root / "input",
                asset_root=root / "assets",
                output_root=root / "output",
            )
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoRunner(), start_worker=False
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/scripts/compile",
                    json={
                        "script": VALID_SINGLE_SCRIPT,
                        "celebrity": "测试人物",
                        "reference_mode": "none",
                        "reference_assets": {
                            "base_image": "@图片1",
                            "face_image": None,
                            "motion_video": None,
                            "voice_audio": "@音频1",
                        },
                        "duration_seconds": 5,
                    },
                )
                self.assertEqual(response.status_code, 201)
                payload = response.json()
                self.assertTrue(payload["review_required"])
                self.assertEqual(payload["segments"][0]["source_text"], VALID_SINGLE_SCRIPT)
                loaded = client.get(payload["get_url"])
                self.assertEqual(loaded.status_code, 200)
                self.assertEqual(loaded.json()["id"], payload["id"])

    def test_api_rejects_missing_reference_mode_before_model_call(self):
        from fastapi.testclient import TestClient
        import mindsync_bridge

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = mindsync_bridge.BridgeSettings(
                cli_path=root / "bin" / "mindsync",
                profile_path=root / "profile",
                state_path=root / "state" / "jobs.sqlite3",
                input_root=root / "input",
                asset_root=root / "assets",
                output_root=root / "output",
            )
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoRunner(), start_worker=False
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/scripts/compile",
                    json={
                        "script": "台词",
                        "celebrity": "测试人物",
                        "ip_style": "沉稳自然、有真实交流感",
                    },
                )
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["detail"]["code"], "REFERENCE_MODE_REQUIRED")

    def test_api_rejects_local_assets_outside_allowed_roots(self):
        from fastapi.testclient import TestClient
        import mindsync_bridge

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = mindsync_bridge.BridgeSettings(
                cli_path=root / "bin" / "mindsync",
                profile_path=root / "profile",
                state_path=root / "state" / "jobs.sqlite3",
                input_root=root / "input",
                asset_root=root / "assets",
                output_root=root / "output",
            )
            outside = root / "outside.png"
            outside.write_bytes(b"png")
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoRunner(), start_worker=False
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/scripts/compile",
                    json={
                        **self.request(reference_mode="none").model_dump(mode="json"),
                        "reference_assets": {
                            "base_image": str(outside),
                            "face_image": None,
                            "motion_video": None,
                            "voice_audio": "@音频1",
                        },
                    },
                )
                self.assertEqual(response.status_code, 422)
                self.assertEqual(
                    response.json()["detail"]["code"], "REFERENCE_ASSET_PATH_NOT_ALLOWED"
                )

    def test_api_accepts_local_assets_inside_reference_asset_root(self):
        from fastapi.testclient import TestClient
        import mindsync_bridge

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reference_root = root / "reference-assets"
            person_root = reference_root / "测试人物"
            person_root.mkdir(parents=True)
            base_image = person_root / "参考图片.png"
            voice_audio = person_root / "参考音频.mp3"
            base_image.write_bytes(b"png")
            voice_audio.write_bytes(b"mp3")
            settings = mindsync_bridge.BridgeSettings(
                cli_path=root / "bin" / "mindsync",
                profile_path=root / "profile",
                state_path=root / "state" / "jobs.sqlite3",
                input_root=root / "input",
                asset_root=root / "assets",
                output_root=root / "output",
                reference_asset_root=reference_root,
            )
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoRunner(), start_worker=False
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/scripts/compile",
                    json={
                        **self.request(reference_mode="none", script=VALID_SINGLE_SCRIPT).model_dump(
                            mode="json"
                        ),
                        "reference_assets": {
                            "base_image": str(base_image),
                            "face_image": None,
                            "motion_video": None,
                            "voice_audio": str(voice_audio),
                        },
                    },
                )

                self.assertEqual(response.status_code, 201)
                self.assertTrue(response.json()["review_required"])

    def test_api_accepts_local_assets_inside_downloads_root(self):
        """The compile endpoint must accept the same Downloads root as jobs."""
        from fastapi.testclient import TestClient
        import mindsync_bridge

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            downloads_root = root / "Downloads"
            downloads_root.mkdir(parents=True)
            base_image = downloads_root / "杨雪口播参考图.png"
            voice_audio = downloads_root / "杨雪参考音频.mp3"
            base_image.write_bytes(b"png")
            voice_audio.write_bytes(b"mp3")
            settings = mindsync_bridge.BridgeSettings(
                cli_path=root / "bin" / "mindsync",
                profile_path=root / "profile",
                state_path=root / "state" / "jobs.sqlite3",
                input_root=root / "input",
                asset_root=root / "assets",
                output_root=root / "output",
                download_root=downloads_root,
            )
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoRunner(), start_worker=False
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/scripts/compile",
                    json={
                        **self.request(reference_mode="none", script=VALID_SINGLE_SCRIPT).model_dump(
                            mode="json"
                        ),
                        "reference_assets": {
                            "base_image": str(base_image),
                            "face_image": None,
                            "motion_video": None,
                            "voice_audio": str(voice_audio),
                        },
                    },
                )

            self.assertEqual(response.status_code, 201)
            self.assertTrue(response.json()["review_required"])


if __name__ == "__main__":
    unittest.main()
