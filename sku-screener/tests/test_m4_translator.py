import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from sku_screener import translator


class M4TranslatorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        env = patch.dict(os.environ, {'SKU_SCREENER_DATA_DIR': str(self.root)})
        env.start()
        self.addCleanup(env.stop)

    def test_local_translation_cleans_promotions_and_preserves_quantities(self):
        examples = (
            ('[Ready Stock] Stainless Steel Cable Clips, pack of 3, 5×8 cm', 'en', 'pack of 3'),
            ('พร้อมส่ง ที่เก็บสายไฟ 3 ชิ้น', 'th', '3 ชิ้น'),
            ('Kẹp dây cáp 3 chiếc freeship', 'vi', '3 chiếc'),
            ('Klip kabel 3 keping penghantaran percuma', 'ms', '3 keping'),
        )
        with patch.object(translator._OPENER, 'open') as remote:
            for title, language, quantity in examples:
                with self.subTest(language=language):
                    result = translator.translate_title(title)
                    self.assertEqual(result['source_language'], language)
                    self.assertEqual(result['method'], 'local')
                    self.assertIn('理线夹', result['translation'])
                    self.assertIn(quantity, result['translation'])
                    self.assertIn(quantity, result['specs'])
            remote.assert_not_called()

    def test_local_chinese_title_builds_targeted_queries(self):
        results = translator.translate_catalog(
            '现货 桌面硅胶理线夹 12 件套 5×8厘米加厚',
            target_languages=['en', 'th', 'vi', 'ms'],
            use_llm=False,
        )
        self.assertEqual(set(results), {'en', 'th', 'vi', 'ms'})
        for target, term in (
            ('en', 'cable clips'), ('th', 'ที่เก็บสายไฟ'),
            ('vi', 'kẹp dây cáp'), ('ms', 'klip kabel'),
        ):
            with self.subTest(target=target):
                result = results[target]
                self.assertIn(term, result['keyword'])
                self.assertNotIn('现货', result['keyword'])
                self.assertEqual(result['specs'], ['12 件套', '5×8厘米'])
        self.assertIn('desktop silicone cable clips', results['en']['keyword'])

    def test_manual_keyword_and_source_image_are_kept_separate(self):
        image_url = 'https://images.example/product.jpg?a=1'
        result = translator.translate_title('Cable clip', keyword=' 理线夹  3 个 & 黑色 ', image_url=image_url)
        link = urlsplit(result['keyword_search_url'])
        self.assertEqual(link.hostname, 's.1688.com')
        self.assertEqual(parse_qs(link.query)['keywords'], ['理线夹 3 个 & 黑色'])
        self.assertEqual(result['image_search_url'], 'https://www.1688.com/')
        self.assertTrue(result['image_search_requires_upload'])
        self.assertEqual(result['image_url'], image_url)
        unsafe = translator.translate_title('Cable clip', image_url='javascript:alert(1)')
        self.assertIsNone(unsafe['image_url'])

    def test_config_masks_the_token_and_keeps_apify_settings(self):
        apify_secrets = self.root / 'secrets.json'
        apify_secrets.write_text('{"apify_api_token":"apify-example"}', encoding='utf-8')
        status = translator.update_llm_config({
            'base_url': 'https://llm.example/v1/', 'model': 'test-model', 'token': 'example-key-1234',
        })
        self.assertEqual(status['token_masked'], '****1234')
        self.assertTrue(status['enabled'])
        self.assertNotIn('example-key-1234', json.dumps(translator.llm_status()))
        self.assertEqual(json.loads(apify_secrets.read_text(encoding='utf-8')), {'apify_api_token': 'apify-example'})
        self.assertTrue(translator.update_llm_config({'model': 'other-model'})['enabled'])
        changed = translator.update_llm_config({'base_url': 'https://other.example/v1'})
        self.assertFalse(changed['enabled'])
        self.assertIsNone(changed['token_masked'])
        with self.assertRaises(translator.TranslationError):
            translator.update_llm_config({'base_url': 'http://llm.example/v1'})

    def test_llm_catalog_uses_one_request_with_multiple_targets(self):
        translator.update_llm_config({
            'base_url': 'https://llm.example/v1', 'model': 'test-model', 'token': 'example-key-1234',
        })
        translations = {
            'en': {
                'translation': 'Pack of 3 wire holders',
                'keyword': 'wire holders',
                'specs': ['3 件'],
                'selling_points': ['compact'],
            },
            'vi': {'translation': 'Kẹp giữ dây 3 chiếc', 'keyword': 'kẹp giữ dây'},
        }
        content = '```json\n{"draft": not valid}\n```\n翻译结果\n' + json.dumps(translations)
        answer = {'choices': [{'message': {'content': content}}]}
        with patch.object(translator._OPENER, 'open') as remote:
            remote.return_value.__enter__.return_value.read.return_value = json.dumps(answer).encode('utf-8')
            results = translator.translate_catalog(
                '理线夹 3 件', target_languages=['en', 'vi'], image_url='https://images.example/product.jpg',
            )
        remote.assert_called_once()
        request = remote.call_args.args[0]
        self.assertEqual(request.full_url, 'https://llm.example/v1/chat/completions')
        self.assertEqual(request.get_header('Authorization'), 'Bearer example-key-1234')
        body = json.loads(request.data)
        payload = json.loads(body['messages'][-1]['content'])
        self.assertEqual(set(payload['target_languages']), {'en', 'vi'})
        self.assertNotIn('images.example', body['messages'][-1]['content'])
        self.assertEqual(results['en']['method'], 'llm')
        self.assertEqual(results['en']['specs'], ['3 件'])
        self.assertEqual(results['en']['selling_points'], ['compact'])
        self.assertEqual(results['vi']['keyword'], 'kẹp giữ dây')

    def test_single_chinese_character_keeps_mixed_english_title_translatable(self):
        result = translator.translate_title('黑 Cable clip')
        self.assertEqual(result['source_language'], 'en')
        self.assertIn('理线夹', result['translation'])

    def test_llm_error_and_disabled_request_fall_back_locally(self):
        translator.update_llm_config({
            'base_url': 'https://llm.example/v1', 'model': 'test-model', 'token': 'example-key-1234',
        })
        with patch.object(translator._OPENER, 'open', side_effect=URLError('example-key-1234')) as remote:
            enabled = translator.translate_title('Cable clips')
            disabled = translator.translate_title('Cable clips', use_llm=False)
            remote.assert_called_once()
        self.assertEqual(enabled['translation'], '理线夹')
        self.assertEqual(enabled['method'], 'local')
        self.assertIn('已使用本地词表', enabled['warning'])
        self.assertNotIn('example-key-1234', json.dumps(enabled))
        self.assertNotIn('warning', disabled)


if __name__ == '__main__':
    unittest.main()
