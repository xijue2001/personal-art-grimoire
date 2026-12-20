"""End-to-end synthetic NAI fixtures. No personal images or network services."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image, PngImagePlugin

from grimoire.catalog import Catalog
from grimoire.prompts import extract_artists


def picture(root, prompt, seed=1, model='5'):
    info = PngImagePlugin.PngInfo()
    info.add_text('Software', 'NovelAI')
    info.add_text('Source', 'NovelAI Diffusion V' + model)
    info.add_text('Description', prompt)
    info.add_text('Comment', json.dumps(dict(prompt=prompt, seed=seed, steps=20, uc='blur')))
    image = Image.new('RGB', (104, 152), ('teal', 'tomato', 'navy', 'gold')[seed % 4])
    image.save(root / f'{seed}.png', pnginfo=info)


class ArtistSyntax(TestCase):
    def test_terminal_digits_survive_copy_and_paste(self):
        for name in ('artist:sample42', 'artist:sample 42', 'artist:123', 'artist:a-5'):
            with self.subTest(name=name):
                key, text = extract_artists('sky, 0.80::artist:first, ' + name + '::, artist:last')
                self.assertEqual(text, '0.8::artist:first::, 0.8::' + name + '::, artist:last')
                self.assertEqual(extract_artists(text), (key, text))
        self.assertEqual(extract_artists('1::0.5::artist:x::::'), ('', ''))
        self.assertEqual(extract_artists('artist:a | artist:b'), ('', ''))


class VariantLibrary(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.db = self.root / 'demo.db'
        self.catalog = Catalog(self.db, self.root)

    def scan(self, *recipes):
        for index, recipe in enumerate(recipes, 1):
            prompt, model = recipe if isinstance(recipe, tuple) else (recipe, '5')
            picture(self.root, prompt, index, model)
        self.catalog.scan(str(self.root))
        self.assertEqual(self.catalog.progress['phase'], 'done')
        self.assertFalse(self.catalog.progress['failed'])

    def test_normalize_without_altering_recipes_or_search(self):
        self.scan('artist:Blue_Sky, 0.82::artist:demo42::, lake',
                  'artist:Blue_Sky, 0.820::artist:demo42::, city',
                  '1::artist:blue sky::, 0.92::artist:demo42::, sun',
                  'artist:blue sky, 1.02::artist:demo42::',
                  'artist:blue sky, {artist:demo42}')
        cards = self.catalog.styles()
        self.assertEqual(cards['total'], 3)
        self.assertEqual(self.catalog.state()['counts']['styles'], 3)
        main, = self.catalog.styles(mode='variants')['items']
        self.assertEqual((main['matches'], main['group_matches'], main['variant_count']), (2, 3, 2))
        detail = self.catalog.styles(style=main['style_key'])
        second = detail['variants'][1]
        self.assertIn('0.82 → 0.92', second['difference'])
        self.assertEqual(self.catalog.styles(query=second['default_title'])['items'][0]['style_key'], second['style_key'])
        self.assertEqual(self.catalog.images(style=second['style_key'])['total'], 1)
        self.assertIn('0.92::artist:demo42::', self.catalog.styles(style=second['style_key'])['entry']['artist_text'])
        self.assertEqual(self.catalog.styles(query='blue_sky, -demo42')['total'], 0)
        self.assertEqual(self.catalog.images()['total'], 5)

    def test_numeric_threshold_applies_at_every_position(self):
        self.scan('0.5::artist:a::, 0.75::artist:b::', '0.4::artist:A::, 0.85::artist:b::',
                  '0.399::artist:a::, 0.951::artist:b::', 'artist:j', '1::artist:J::',
                  '-0.4::artist:q::', '-0.41::artist:q::')
        self.assertEqual(self.catalog.styles()['total'], 5)
        self.assertEqual(self.catalog.styles(mode='variants')['total'], 2)

    def test_merging_is_optional_and_reversible(self):
        base = 'artist:a, artist:b, artist:c, artist:d'
        self.scan(base, base + ', artist:e', base + ', artist:f',
                  'artist:b, artist:a, artist:c, artist:d', 'artist:unrelated', (base, '4.5'))
        self.assertEqual(self.catalog.styles()['total'], 6)
        self.assertEqual(self.catalog.styles(mode='similar')['total'], 4)
        first = self.catalog.styles(query='artist:a, -artist:e, -artist:f', model='NAI 5')['items']
        key = next(r['style_key'] for r in first if r['artist_text'] == base)
        detail = self.catalog.styles(style=key)
        self.assertEqual(len(detail['similar']), 3)
        self.assertTrue(all(v['model_version'] == 'NAI 5' for v in detail['similar']))
        other = next(v['style_key'] for v in detail['similar'] if 'artist:e' in v['artist_text'])
        unrelated = self.catalog.styles(query='unrelated')['items'][0]['style_key']
        different_model = self.catalog.styles(model='NAI 4.5')['items'][0]['style_key']
        for invalid in (different_model, unrelated, key, None):
            with self.assertRaises(ValueError):
                self.catalog.change_group('merge', key, invalid)
        self.catalog.change_group('merge', key, other)
        self.assertEqual(Catalog(self.db, self.root).styles()['total'], 5)
        self.catalog.change_group('split', other)
        self.assertEqual(self.catalog.styles()['total'], 6)
        self.catalog.change_group('merge', other, key)
        self.catalog.change_group('auto', other)
        self.assertEqual(self.catalog.styles()['total'], 6)

    def test_split_edit_trash_and_restore_are_per_version(self):
        self.scan('artist:sample_one', 'artist:Sample One', ('artist:sample_one', '4.5'))
        nai5, = self.catalog.styles(model='NAI 5')['items']
        nai45, = self.catalog.styles(model='NAI 4.5')['items']
        key = next(v['style_key'] for v in self.catalog.styles(style=nai5['style_key'])['variants']
                   if self.catalog.styles(style=v['style_key'])['entry']['artist_text'] == 'artist:sample_one')
        self.assertNotEqual(key, nai45['style_key'])
        self.assertEqual(len(self.catalog.styles(style=key)['models']), 2)
        item, = self.catalog.images(style=key)['items']
        self.assertEqual(self.catalog.image(item['digest'])['style_key'], key)
        with self.assertRaises(ValueError):
            self.catalog.update_edit('style', key, {'cover': nai45['digest']})
        self.catalog.update_edit('style', key, dict(cover=item['digest'], title='手写名称', notes='保留', favorite=True))
        self.assertEqual(self.catalog.styles(mode='favorite')['items'][0]['style_key'], key)
        self.assertEqual(self.catalog.styles(query='保留')['total'], 1)
        self.catalog.change_group('split', key)
        self.scan()
        self.catalog = Catalog(self.db, self.root)
        self.assertEqual(self.catalog.styles()['total'], 3)
        self.catalog.set_trash('style', key, True)
        self.assertEqual(self.catalog.styles(model='NAI 4.5')['total'], 1)
        self.assertEqual(self.catalog.styles()['total'], 2)
        self.assertEqual(self.catalog.styles(in_trash=True)['total'], 1)
        self.assertEqual(self.catalog.images()['total'], 3)
        self.catalog.set_trash('style', key, False)
        self.catalog.change_group('auto', key)
        self.assertEqual(self.catalog.styles()['total'], 2)
        restored = self.catalog.styles(style=key)['entry']
        self.assertEqual((restored['title'], restored['favorite'], restored['pinned']), ('手写名称', 1, item['digest']))
        self.catalog.set_trash('image', item['digest'], True)
        self.assertEqual(self.catalog.styles(mode='variants')['total'], 0)
        self.catalog.set_trash('image', item['digest'], False)
        self.assertEqual(self.catalog.styles(mode='variants')['total'], 1)

    def test_index_repair_idempotent_and_preserves_number_and_cover(self):
        self.scan('artist:existing', '0.5::artist:name123::')
        entry, = self.catalog.styles(query='existing')['items']
        key = entry['style_key']
        self.catalog.update_edit('style', key, {'favorite': True, 'cover': entry['digest']})
        with self.catalog.db() as db:
            db.execute("DELETE FROM preferences WHERE name='artist_numeric_suffix_v1'")
            db.execute("DELETE FROM style_numbers WHERE style!=?", (key,))
            db.execute("UPDATE assets SET artist_text='',style_key='' WHERE style_key!=?", (key,))
        with patch('grimoire.catalog.inspect', side_effect=AssertionError('Do not read images')):
            for _ in range(2):
                self.catalog = Catalog(self.db, self.root)
                self.assertEqual(self.catalog.styles()['total'], 2)
                original = self.catalog.styles(style=key)['entry']
                self.assertEqual(original['style_ordinal'], entry['style_ordinal'])
                self.assertEqual(original['pinned'], entry['digest'])
                self.assertTrue(original['favorite'])
                self.assertEqual(self.catalog.styles(query='name123')['total'], 1)

    def test_pagination_and_incremental_scan(self):
        self.scan(*(f'artist:sample{n}' for n in range(29)))
        first = self.catalog.styles()
        second = self.catalog.styles(page=2)
        self.assertEqual(len(first['items']), 24)
        self.assertEqual(len(second['items']), 5)
        self.assertEqual([r['style_ordinal'] for r in first['items']+second['items']], list(range(1, 30)))
        picture(self.root, '1.06::artist:sample1::', 40)
        self.scan()
        self.assertEqual(self.catalog.styles()['total'], 29)
        self.assertEqual(self.catalog.styles(mode='variants')['total'], 1)
