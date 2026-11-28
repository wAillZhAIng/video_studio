import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import ai_audio, main, script_agent


class ScriptAgentAndLocalPlanTests(unittest.TestCase):
    def test_generate_editing_script_dispatches_codex_and_antigravity_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref_path = root / 'ref.mp4'
            ref_path.write_bytes(b'dummy-video')
            fake_frame = root / 'f1.jpg'
            fake_frame.write_bytes(b'jpg')

            captured_cmds = []

            def fake_run(cmd, **kwargs):
                captured_cmds.append((cmd, kwargs))
                if '-o' in cmd:
                    out_idx = cmd.index('-o') + 1
                    Path(cmd[out_idx]).write_text('```text\n配音语言: en-US\n快节奏剪辑\n```', encoding='utf-8')
                    return type('Proc', (), {'returncode': 0, 'stdout': b'', 'stderr': b''})()
                return type('Proc', (), {'returncode': 0, 'stdout': '配音语言: ja-JP\n节奏明快'.encode('utf-8'), 'stderr': b''})()

            with patch.object(script_agent, 'discover_codex_binary', return_value='C:/fake/codex.exe'), \
                    patch.object(script_agent, 'discover_antigravity_binary', return_value='C:/fake/agy.exe'), \
                    patch.object(script_agent, 'discover_rea_video_binary', return_value=None), \
                    patch.object(script_agent, 'extract_frames', return_value=[(1.0, fake_frame)]), \
                    patch.object(script_agent.subprocess, 'run', side_effect=fake_run):
                codex_out = script_agent.generate_editing_script(
                    agent='codex',
                    reference_video_path=ref_path,
                    reference_meta={'name': 'ref.mp4', 'duration': 6.0, 'width': 1080, 'height': 1920, 'has_audio': True},
                    source_metas=[{'name': 's1.mp4', 'type': 'video', 'duration': 10.0, 'width': 1080, 'height': 1920}],
                    ffmpeg='ffmpeg',
                    prompt_template='自定义提示词',
                )
                agy_out = script_agent.generate_editing_script(
                    agent='antigravity',
                    reference_video_path=ref_path,
                    reference_meta={'name': 'ref.mp4', 'duration': 6.0, 'width': 1080, 'height': 1920, 'has_audio': True},
                    source_metas=[{'name': 's1.mp4', 'type': 'video', 'duration': 10.0, 'width': 1080, 'height': 1920}],
                    ffmpeg='ffmpeg',
                    prompt_template='自定义提示词',
                )

            self.assertEqual(codex_out, '配音语言: en-US\n快节奏剪辑')
            self.assertEqual(agy_out, '配音语言: ja-JP\n节奏明快')
            self.assertEqual(captured_cmds[0][0][:2], ['C:/fake/codex.exe', 'exec'])
            self.assertIn('-i', captured_cmds[0][0])
            self.assertEqual(captured_cmds[1][0][0], 'C:/fake/agy.exe')
            self.assertTrue(any(arg.startswith('--print=') for arg in captured_cmds[1][0]))

    def test_run_antigravity_with_schema_uses_json_output_format_and_unwraps_structured_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            schema_file = work_dir / 'schema.json'
            schema_file.write_text('{"type":"object"}', encoding='utf-8')
            captured = {}

            def fake_run(cmd, **_kwargs):
                captured['cmd'] = cmd
                envelope = {
                    'conversation_id': 'test-conv',
                    'status': 'SUCCESS',
                    'response': '{"explanation":"ok","clips":[]}',
                    'structured_output': {'explanation': 'ok', 'clips': [{'id': 'x'}]},
                }
                return type('Proc', (), {
                    'returncode': 0,
                    'stdout': json.dumps(envelope).encode('utf-8'),
                    'stderr': b'',
                })()

            with patch.object(script_agent.subprocess, 'run', side_effect=fake_run):
                raw = script_agent._run_antigravity(
                    binary='C:/fake/agy.exe', prompt='test', work_dir=work_dir, output_schema=schema_file,
                )
            fmt_idx = captured['cmd'].index('--output-format')
            self.assertEqual(captured['cmd'][fmt_idx + 1], 'json')
            self.assertIn('--json-schema', captured['cmd'])
            self.assertEqual(json.loads(raw), {'explanation': 'ok', 'clips': [{'id': 'x'}]})

    def test_rea_video_breakdown_is_cached_and_injected_into_script_and_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref_path = root / 'ref_media_id'
            ref_path.write_bytes(b'dummy-ref-video')
            fake_frame = root / 'f1.jpg'
            fake_frame.write_bytes(b'jpg')
            calls = []

            def fake_run(cmd, **_kwargs):
                calls.append(cmd)
                if len(cmd) >= 2 and cmd[1] == 'decompose':
                    out_dir = Path(cmd[cmd.index('-o') + 1])
                    (out_dir / 'video').mkdir(parents=True, exist_ok=True)
                    (out_dir / 'VIDEO.md').write_text('# VIDEO.md\n节奏紧凑 120 BPM', encoding='utf-8')
                    (out_dir / 'breakdown.json').write_text('{}', encoding='utf-8')
                    (out_dir / 'video' / 'rhythm.md').write_text('0-3s 快切，卡点剪辑', encoding='utf-8')
                    (out_dir / 'storyboard.jpg').write_bytes(b'storyboard-jpg')
                    return type('Proc', (), {'returncode': 0, 'stdout': b'', 'stderr': b''})()
                if len(cmd) >= 2 and cmd[1] == 'summary':
                    return type('Proc', (), {'returncode': 0, 'stdout': 'Shots: 5 | BPM: 120'.encode('utf-8'), 'stderr': b''})()
                if '-o' in cmd:
                    out_idx = cmd.index('-o') + 1
                    Path(cmd[out_idx]).write_text('配音语言: en-US\n已融合 rea-video 拆片节奏', encoding='utf-8')
                return type('Proc', (), {'returncode': 0, 'stdout': b'', 'stderr': b''})()

            with patch.object(script_agent, 'discover_rea_video_binary', return_value='C:/fake/rea-video.exe'), \
                    patch.object(script_agent, 'discover_codex_binary', return_value='C:/fake/codex.exe'), \
                    patch.object(script_agent, 'extract_frames', return_value=[(1.0, fake_frame)]), \
                    patch.object(script_agent.subprocess, 'run', side_effect=fake_run):
                first = script_agent.analyze_with_rea_video(
                    reference_video_path=ref_path,
                    reference_meta={'name': 'ref.mp4', 'sha256': 'abc123'},
                    ffmpeg='ffmpeg', cache_root=root,
                )
                second = script_agent.analyze_with_rea_video(
                    reference_video_path=ref_path,
                    reference_meta={'name': 'ref.mp4', 'sha256': 'abc123'},
                    ffmpeg='ffmpeg', cache_root=root,
                )
                self.assertIsNotNone(first)
                self.assertEqual(first['summary'], 'Shots: 5 | BPM: 120')
                self.assertIn('120 BPM', first['video_md'])
                self.assertEqual(second['summary'], first['summary'])
                # Second call hit cache: decompose was called only once
                self.assertEqual(sum(1 for c in calls if len(c) >= 2 and c[1] == 'decompose'), 1)

                captured_prompts = []
                orig_codex = script_agent._run_codex
                def spy_codex(**kw):
                    captured_prompts.append(kw['prompt'])
                    return orig_codex(**kw)

                with patch.object(script_agent, '_run_codex', side_effect=spy_codex):
                    script = script_agent.generate_editing_script(
                        agent='codex',
                        reference_video_path=ref_path,
                        reference_meta={'name': 'ref.mp4', 'sha256': 'abc123', 'duration': 6.0, 'width': 1080, 'height': 1920, 'has_audio': True},
                        source_metas=[{'name': 's1.mp4', 'type': 'video', 'duration': 8.0, 'width': 1080, 'height': 1920}],
                        ffmpeg='ffmpeg', cache_root=root,
                    )
                self.assertIn('rea-video', script)
                self.assertIn('rea-video 引擎参考视频专业拆片结果', captured_prompts[0])
                self.assertIn('Shots: 5 | BPM: 120', captured_prompts[0])

    def test_edge_tts_voice_selection_and_dispatch(self):
        self.assertEqual(ai_audio._edge_voice('en-US', 'warm female', ''), 'en-US-AvaNeural')
        self.assertEqual(ai_audio._edge_voice('en-US', 'deep male', ''), 'en-US-AndrewNeural')
        self.assertEqual(ai_audio._edge_voice('zh-CN', 'warm', ''), 'zh-CN-XiaoxiaoNeural')
        self.assertEqual(ai_audio._edge_voice('ja-JP', 'warm', 'custom-voice'), 'custom-voice')

        with patch.object(ai_audio, 'synthesize_speech_edge') as edge_mock:
            ai_audio.synthesize_speech(
                text='Hello world', locale='en-US', voice_style='warm',
                base_url='local://edge-tts', api_key='', tts_model='edge-tts',
                tts_voice='', ffmpeg='ffmpeg', output=Path('out.wav'),
            )
            edge_mock.assert_called_once()

    def test_ai_plan_local_agent_mode_runs_without_cloud_api_keys(self):
        cid = '1' * 32
        rid = '4' * 32
        items = {
            cid: {'id': cid, 'name': 'source.mp4', 'type': 'video', 'duration': 8.0,
                  'width': 1080, 'height': 1920, 'display_width': 1080, 'display_height': 1920,
                  'fps_num': 30, 'fps_den': 1, 'has_audio': True},
            rid: {'id': rid, 'name': 'ref.mp4', 'type': 'video', 'duration': 6.0,
                  'width': 1080, 'height': 1920, 'display_width': 1080, 'display_height': 1920,
                  'fps_num': 30, 'fps_den': 1, 'has_audio': True},
        }
        fake_plan = {
            'explanation': '按参考节奏混剪',
            'clips': [{'candidate_index': 0, 'id': cid, 'start': 0.0, 'end': 4.0, 'speed': 1.0}],
            'audio_script': {
                'requested_speech_locale': 'en-US',
                'requested_subtitle_locale': 'en-US',
                'requested_music_style': 'pop',
                'speech_locale': 'en-US',
                'subtitle_locale': 'en-US',
                'music_style': 'pop',
                'voice_style': 'bright',
                'cues': [{'speech': 'Fresh look.', 'subtitle': 'Fresh look.'}],
            },
        }
        fake_mix = {'narrationId': 'a' * 32, 'narrationDuration': 2.0, 'musicId': 'b' * 32,
                    'speechLocale': 'en-US', 'subtitleLocale': 'en-US', 'musicStyle': 'pop'}
        fake_captions = [{'text': 'Fresh look.', 'start': 0.0, 'end': 2.0}]

        with patch.object(main, 'get_item', side_effect=lambda mid: items[mid]), \
                patch.object(script_agent, 'plan_mix_with_agent', return_value=fake_plan) as plan_mock, \
                patch.object(main, 'build_complete_mix', return_value=(fake_mix, fake_captions)) as mix_mock:
            result = main.ai_plan({
                'execution_mode': 'local_agent',
                'script_agent': 'codex',
                'local_tts_mode': 'edge_tts',
                'complete_mix': True,
                'prompt': '模仿参考视频\n配音语言: en-US\n配乐风格: pop',
                'reference_video_id': rid,
                'clips': [{'id': cid, 'start': 0, 'end': 8}],
            })

        self.assertEqual(result['agentUsed'], 'codex')
        self.assertEqual(result['clips'][0]['id'], cid)
        self.assertEqual(result['audioMix']['musicStyle'], 'pop')
        plan_mock.assert_called_once()
        # Verify edge-tts was passed to build_complete_mix with empty api_key
        self.assertEqual(mix_mock.call_args.args[4], 'local://edge-tts')
        self.assertEqual(mix_mock.call_args.args[5], '')
        self.assertEqual(mix_mock.call_args.args[6], 'edge-tts')


if __name__ == '__main__':
    unittest.main()
