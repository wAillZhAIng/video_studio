import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import feishu_sync, main, script_agent


class FeishuSyncUnitTests(unittest.TestCase):
    def test_parse_wiki_and_base_urls(self):
        wiki = feishu_sync.parse_feishu_table_url(
            'https://example.feishu.cn/wiki/ExampleWikiToken123?table=tblExample123&view=vewExample123'
        )
        self.assertEqual(wiki, {
            'kind': 'wiki',
            'token': 'ExampleWikiToken123',
            'table_id': 'tblExample123',
            'view_id': 'vewExample123',
        })
        base = feishu_sync.parse_feishu_table_url('https://my.larksuite.com/base/bascn123?table=tbl999')
        self.assertEqual(base['kind'], 'base')
        self.assertEqual(base['token'], 'bascn123')
        self.assertEqual(base['table_id'], 'tbl999')

        for bad in ('http://example.feishu.cn/wiki/abc', 'https://evil.example/wiki/abc', ''):
            with self.assertRaises(feishu_sync.FeishuError):
                feishu_sync.parse_feishu_table_url(bad)

    def test_resolve_field_map_and_cell_extractors(self):
        fields = [
            {'field_name': '上传时间', 'type': 1001},
            {'field_name': '参考视频', 'type': 17},
            {'field_name': '原始素材', 'type': 17},
            {'field_name': '剪辑脚本', 'type': 1},
            {'field_name': '是否已剪辑', 'type': 7},
        ]
        mapping = feishu_sync.resolve_field_map(fields)
        self.assertEqual(mapping, feishu_sync.DEFAULT_FIELD_NAMES)
        self.assertEqual(feishu_sync.extract_text_value([{'text': '第一行\n'}, {'text': '第二行'}]), '第一行\n第二行')
        self.assertTrue(feishu_sync.extract_checkbox_value(True))
        self.assertFalse(feishu_sync.extract_checkbox_value(False))
        self.assertFalse(feishu_sync.extract_checkbox_value(None))

        name_multi = feishu_sync.build_folder_name(
            1732700000000, [{'name': 'clip_a.mp4'}, {'name': 'clip_b.mp4'}], 'rec123456'
        )
        self.assertIn('clip_a', name_multi)
        self.assertIn('_2素材', name_multi)

    def test_feishu_sync_job_single_and_multi_assets_dedup_and_mark_edited(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_dir = root / 'media'
            media_dir.mkdir()
            folders_file = root / 'task-folders.json'
            media_store = {}
            folder_store = []
            sync_store = {
                'a' * 32: {
                    'id': 'a' * 32, 'status': 'running', 'progress': 0, 'message': '',
                    'total_rows': 0, 'processed_rows': 0, 'created_folders': 0,
                    'updated_folders': 0, 'generated_scripts': 0, 'skipped_rows': 0,
                    'errors': [], 'logs': [],
                }
            }

            updated_records = []
            download_calls = []

            class FakeClient:
                def __init__(self, app_id, app_secret):
                    self.app_id = app_id
                    self.app_secret = app_secret

                def resolve_bitable_target(self, _url):
                    return {'app_token': 'app_tok', 'table_id': 'tbl_1', 'view_id': 'vew_1', 'title': '自动剪辑表'}

                def list_fields(self, _app, _tbl):
                    return [
                        {'field_name': '上传时间', 'type': 1001},
                        {'field_name': '参考视频', 'type': 17},
                        {'field_name': '原始素材', 'type': 17},
                        {'field_name': '剪辑脚本', 'type': 1},
                        {'field_name': '是否已剪辑', 'type': 7},
                    ]

                def list_records(self, _app, _tbl, _view=None):
                    return [
                        {
                            'record_id': 'rec_single',
                            'fields': {
                                '上传时间': 1732700000000,
                                '参考视频': [{'file_token': 'tok_ref', 'name': 'ref.mp4'}],
                                '原始素材': [{'file_token': 'tok_src1', 'name': 'raw1.mp4'}],
                                '剪辑脚本': '',
                                '是否已剪辑': False,
                            },
                        },
                        {
                            'record_id': 'rec_multi',
                            'fields': {
                                '上传时间': 1732700060000,
                                '参考视频': [{'file_token': 'tok_ref', 'name': 'ref.mp4'}],
                                '原始素材': [
                                    {'file_token': 'tok_src2', 'name': 'raw2.mp4'},
                                    {'file_token': 'tok_src3', 'name': 'raw3.mp4'},
                                ],
                                '剪辑脚本': '已有手工脚本\n配音语言: en-US',
                                '是否已剪辑': False,
                            },
                        },
                        {
                            'record_id': 'rec_done',
                            'fields': {
                                '上传时间': 1732700120000,
                                '参考视频': [{'file_token': 'tok_ref', 'name': 'ref.mp4'}],
                                '原始素材': [{'file_token': 'tok_src4', 'name': 'raw4.mp4'}],
                                '剪辑脚本': '已完成',
                                '是否已剪辑': True,
                            },
                        },
                    ]

                def download_attachment(self, attachment, dest_path, **_kw):
                    download_calls.append(attachment['file_token'])
                    dest_path.write_bytes(b'fake-video-' + attachment['file_token'].encode())
                    return 'hash_' + attachment['file_token'], 20

                def update_record(self, app_token, table_id, record_id, fields):
                    updated_records.append((app_token, table_id, record_id, fields))
                    return {'record': {'record_id': record_id, 'fields': fields}}

            def fake_probe(_path, _name=None):
                return {
                    'type': 'video', 'duration': 8.0, 'width': 1080, 'height': 1920,
                    'display_width': 1080, 'display_height': 1920,
                    'fps_num': 30, 'fps_den': 1, 'has_audio': True, 'mime_type': None,
                }

            with patch.object(main, 'DATA', root), \
                    patch.object(main, 'MEDIA', media_dir), \
                    patch.object(main, 'TASK_FOLDERS_FILE', folders_file), \
                    patch.object(main, 'media', media_store), \
                    patch.object(main, 'task_folders', folder_store), \
                    patch.object(main, 'sync_jobs', sync_store), \
                    patch.object(main, 'probe', side_effect=fake_probe), \
                    patch.object(feishu_sync, 'FeishuClient', FakeClient), \
                    patch.object(script_agent, 'generate_editing_script', return_value='自动生成的剪辑脚本\n配音语言: en-US') as gen_mock:
                main.run_feishu_sync_job('a' * 32, {
                    'feishu_app_id': 'cli_test',
                    'feishu_app_secret': 'sec_test',
                    'feishu_table_url': 'https://example.feishu.cn/wiki/ExampleWikiToken123?table=tblExample123',
                    'script_agent': 'antigravity',
                    'script_prompt_template': '自定义模板',
                })

                job = sync_store['a' * 32]
                self.assertEqual(job['status'], 'done')
                self.assertEqual(job['created_folders'], 2)
                self.assertEqual(job['generated_scripts'], 1)
                self.assertEqual(len(folder_store), 2)

                # Reference video tok_ref should only be downloaded ONCE across both rows
                self.assertEqual(download_calls.count('tok_ref'), 1)
                self.assertEqual(gen_mock.call_count, 1)
                self.assertEqual(gen_mock.call_args.kwargs['agent'], 'antigravity')
                self.assertEqual(gen_mock.call_args.kwargs['prompt_template'], '自定义模板')

                # Single-asset row has 1 media_id; multi-asset row has 2 media_ids in 1 folder
                single_folder = next(f for f in folder_store if f['feishu_record_id'] == 'rec_single')
                multi_folder = next(f for f in folder_store if f['feishu_record_id'] == 'rec_multi')
                self.assertEqual(len(single_folder['media_ids']), 1)
                self.assertEqual(len(multi_folder['media_ids']), 2)
                self.assertEqual(single_folder['prompt'], '自动生成的剪辑脚本\n配音语言: en-US')
                self.assertEqual(multi_folder['prompt'], '已有手工脚本\n配音语言: en-US')

                # Script was written back to Feishu for rec_single only
                self.assertEqual(len(updated_records), 1)
                self.assertEqual(updated_records[0][2], 'rec_single')
                self.assertEqual(updated_records[0][3], {'剪辑脚本': '自动生成的剪辑脚本\n配音语言: en-US'})

                # Mark edited writes back checkbox True and updates local folder flag
                res = main.mark_folder_edited_in_feishu({
                    'task_folder_id': single_folder['id'],
                    'feishu_app_id': 'cli_test',
                    'feishu_app_secret': 'sec_test',
                })
                self.assertTrue(res['feishu_synced'])
                self.assertTrue(single_folder['feishu_edited'])
                self.assertEqual(updated_records[-1][2], 'rec_single')
                self.assertEqual(updated_records[-1][3], {'是否已剪辑': True})


if __name__ == '__main__':
    unittest.main()
