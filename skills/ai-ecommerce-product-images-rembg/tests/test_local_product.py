import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from PIL import Image, ImageChops, ImageDraw

SCRIPT=Path(__file__).resolve().parents[1]/'scripts'/'local_product.py'
sys.path.insert(0, str(SCRIPT.parent))
import local_product


class LocalProductTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='商品图 测试 '); self.root=Path(self.temp.name)
    def tearDown(self): self.temp.cleanup()
    def run_tool(self,*args,ok=True,env=None):
        p=subprocess.run([sys.executable,'-X','utf8',str(SCRIPT),*map(str,args)],
                         capture_output=True,encoding='utf-8',env=env)
        if ok: self.assertEqual(p.returncode,0,p.stderr)
        else: self.assertNotEqual(p.returncode,0)
        return p
    def test_alpha_identity_and_white_composition_and_no_overwrite(self):
        image=Image.new('RGBA',(100,80),(0,0,0,0)); draw=ImageDraw.Draw(image)
        draw.rectangle((25,10,75,70),fill=(123,67,34,255));draw.rectangle((40,30,60,36),fill=(15,12,10,255))
        src=self.root/'source.png'; image.save(src); out=self.root/'out'
        self.run_tool(src,'--out',out,'--size','256','--upscale-limit','1','--strength','0','--sharpness','0')
        native=Image.open(out/'native_original_rgba.png'); enhanced=Image.open(out/'native_enhanced_rgba.png')
        self.assertEqual(native.tobytes(),enhanced.tobytes())
        transparent=Image.open(out/'transparent.png').convert('RGBA'); white=Image.open(out/'white.png').convert('RGB')
        self.assertEqual(transparent.getpixel((0,0))[3],0); self.assertEqual(white.getpixel((0,0)),(255,255,255))
        expected=Image.new('RGB',transparent.size,'white'); expected.paste(transparent,mask=transparent.getchannel('A'))
        self.assertEqual(expected.tobytes(),white.tobytes())
        report=json.loads((out/'review.json').read_text(encoding='utf-8')); self.assertEqual(report['review_status'],'待人工复核');self.assertEqual(report['upscale_ratio'],1)
        self.run_tool(src,'--out',out,ok=False)

    def test_canvas_fills_and_corrects_small_tilt_in_both_orientations(self):
        for direction, size in [('horizontal', (330, 96)), ('vertical', (96, 330))]:
            with self.subTest(direction=direction):
                source = self.root / f'{direction}.png'
                packshot = Image.new('RGBA', size, (148, 106, 73, 255))
                tilted = packshot.rotate(-4, resample=Image.Resampling.BICUBIC, expand=True)
                canvas = Image.new('RGBA', (440, 440))
                canvas.alpha_composite(tilted, ((440-tilted.width)//2, (440-tilted.height)//2))
                canvas.save(source)
                out = self.root / direction
                self.run_tool(source, '--out', out, '--size', '320', '--strength', 0, '--sharpness', 0)
                report = json.loads((out/'review.json').read_text(encoding='utf-8'))
                self.assertAlmostEqual(report['framing']['rotation_degrees'], 4, delta=.25)
                self.assertAlmostEqual(report['framing']['actual_fill'], .96, delta=.003)
                with Image.open(out/'transparent.png') as transparent, Image.open(out/'white.png') as white:
                    alpha = transparent.getchannel('A')
                    self.assertEqual(local_product.alignment_angle(alpha.crop(alpha.getbbox())), 0)
                    expected = Image.new('RGB', white.size, 'white')
                    expected.paste(transparent, mask=alpha)
                    self.assertIsNone(ImageChops.difference(expected, white).getbbox())
                preserve = out.with_name(direction+'-preserve')
                self.run_tool(source, '--out', preserve, '--size', '320', '--keep-tilt')
                report = json.loads((preserve/'review.json').read_text(encoding='utf-8'))
                self.assertEqual(report['framing']['rotation_degrees'], 0)

    @unittest.skipUnless(importlib.util.find_spec('cv2'), 'surface retouch requires OpenCV')
    def test_stain_cleanup_changes_only_expected_pixels_and_preserves_print(self):
        source = self.root / 'stained.png'
        image = Image.new('RGBA', (260, 360))
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 24, 230, 332), fill=(224, 219, 211, 255))
        draw.rectangle((31, 42, 229, 147), fill=(30, 142, 124, 255))
        draw.ellipse((58, 244, 62, 248), fill=(103, 93, 78, 255))
        draw.ellipse((120, 90, 125, 95), fill=(32, 20, 21, 255))
        draw.ellipse((84, 162, 92, 170), fill=(221, 208, 158, 255))
        for left in (154, 160, 166, 172):
            draw.rectangle((left, 225, left+2, 234), fill=(20, 20, 20, 255))
        image.save(source)
        out = self.root / 'cleaned'
        self.run_tool(source, '--out', out, '--strength', 0, '--sharpness', 0,
                      '--stain-point', 122, 92, 4)
        with Image.open(out/'native_original_rgba.png') as before, Image.open(out/'native_enhanced_rgba.png') as after:
            self.assertIsNone(ImageChops.difference(before.getchannel('A'), after.getchannel('A')).getbbox())
            self.assertGreater(after.getpixel((60-30, 246-24))[0], 211)
            self.assertGreater(after.getpixel((122-30, 92-24))[1], 128)
            for rect in ((80, 158, 96, 175), (151, 222, 178, 238)):
                box = tuple(value - (30 if index%2 == 0 else 24) for index, value in enumerate(rect))
                self.assertIsNone(ImageChops.difference(before.crop(box).convert('RGB'),
                                                         after.crop(box).convert('RGB')).getbbox())
        report = json.loads((out/'review.json').read_text(encoding='utf-8'))
        self.assertGreater(report['retouch']['pixels_changed'], 1)
        self.assertEqual(len(report['retouch']['regions']), 2)

    @unittest.skipUnless(importlib.util.find_spec('cv2'), 'surface retouch requires OpenCV')
    def test_confirmed_stain_radius_keeps_cap_ribs_outside_true_spot(self):
        image = Image.new('RGBA', (160, 128))
        draw = ImageDraw.Draw(image)
        for x in range(image.width):
            shade = 27 if x % 8 < 4 else 0
            draw.line((x, 0, x, image.height-1), fill=(225-shade, 216-shade, 204-shade, 255))
        stained = image.copy()
        ImageDraw.Draw(stained).rectangle((77, 58, 81, 62), fill=(92, 71, 55, 255))
        fixed, report = local_product.clean_surface(stained, [(79, 60, 9)], automatic=False)
        self.assertEqual(report['pixels_changed'], 25)
        self.assertEqual(report['regions'], [[77, 58, 82, 63]])
        self.assertEqual(fixed.tobytes(), image.tobytes())

    @unittest.skipUnless(importlib.util.find_spec('cv2'), 'surface retouch requires OpenCV')
    def test_confirmed_stain_at_unrecoverable_color_corner_is_left_intact(self):
        image = Image.new('RGBA', (120, 120), 'white')
        draw = ImageDraw.Draw(image)
        draw.rectangle((60, 0, 119, 59), fill='#23ab86')
        draw.rectangle((0, 60, 59, 119), fill='#cb788c')
        draw.rectangle((60, 60, 119, 119), fill='#f0bf72')
        draw.rectangle((58, 58, 62, 62), fill='#141810')
        fixed, report = local_product.clean_surface(image, [(60, 60, 9)], automatic=False)
        self.assertEqual(report['pixels_changed'], 0)
        self.assertTrue(report['unmatched_points'] or report['unrepaired_regions'])
        self.assertEqual(fixed.tobytes(), image.tobytes())

    def test_manual_matte_and_mismatched_mask(self):
        src=self.root/'source.png';Image.new('RGB',(100,80),(120,80,50)).save(src)
        mask=Image.new('L',(100,80),0); ImageDraw.Draw(mask).rectangle((25,10,75,70),fill=255); mask.save(self.root/'mask.png')
        self.run_tool(src,'--out',self.root/'good','--mask',self.root/'mask.png','--size','256')
        tone=json.loads((self.root/'good'/'review.json').read_text(encoding='utf-8'))['tone']
        self.assertGreater(tone['median_luma_after'],tone['median_luma_before']+15)
        self.assertGreater(tone['median_chroma_after'],tone['median_chroma_before'])
        with Image.open(self.root/'good'/'white.png') as white, Image.open(self.root/'good'/'transparent.png') as transparent:
            self.assertEqual(white.getpixel((128,128)),transparent.getpixel((128,128))[:3])
            self.assertNotEqual(white.getpixel((128,128)),(120,80,50))
        bad=self.root/'bad.png'; Image.new('L',(4,4),255).save(bad)
        self.run_tool(src,'--out',self.root/'bad','--mask',bad,ok=False)
        self.assertFalse((self.root/'bad').exists())

    def test_bright_saturated_stock_and_dark_print_keep_their_colors(self):
        source = self.root / 'saturated.png'
        original = Image.new('RGBA', (100, 80))
        draw = ImageDraw.Draw(original)
        draw.rectangle((10, 10, 89, 69), fill=(13, 19, 23, 255))
        draw.rectangle((10, 10, 28, 69), fill=(22, 73, 234, 255))
        original.save(source)
        out = self.root / 'saturated'
        self.run_tool(source, '--out', out, '--sharpness', '0')
        with Image.open(out / 'native_enhanced_rgba.png') as image:
            self.assertEqual(image.tobytes(), original.crop((10, 10, 90, 70)).tobytes())

    def test_neutral_sample_corrects_cast_from_opaque_material(self):
        source = self.root / 'cast.png'
        original = Image.new('RGBA', (100, 80))
        draw = ImageDraw.Draw(original)
        draw.rectangle((10, 10, 89, 69), fill=(108, 111, 94, 255))
        draw.rectangle((30, 25, 69, 54), fill=(169, 113, 40, 255))
        original.save(source)
        out = self.root / 'neutral'
        self.run_tool(source, '--out', out, '--neutral-rect', 12, 12, 26, 22)
        with Image.open(out / 'native_enhanced_rgba.png') as image:
            neutral = image.getpixel((8, 8))[:3]
            self.assertLessEqual(max(neutral) - min(neutral), 1)
            self.assertEqual(image.getchannel('A').getextrema(), (255, 255))
        self.run_tool(source, '--out', self.root / 'invalid-neutral',
                      '--neutral-rect', 35, 29, 65, 50, ok=False)

    def test_soft_source_alpha_is_preserved_even_without_opaque_pixels(self):
        source = self.root / 'soft.png'
        original = Image.new('RGBA', (100, 80))
        draw = ImageDraw.Draw(original)
        draw.ellipse((15, 10, 85, 70), fill=(108, 111, 94, 92))
        draw.ellipse((25, 20, 75, 60), fill=(108, 111, 94, 110))
        original.save(source)
        out = self.root / 'soft'
        self.run_tool(source, '--out', out)
        with Image.open(out / 'mask.png') as matte:
            self.assertEqual(matte.tobytes(), original.getchannel('A').tobytes())
        report = json.loads((out / 'review.json').read_text(encoding='utf-8'))
        self.assertEqual(report['tone']['measurement_region'], 'high-alpha')

    def test_opaque_refinement_cleans_the_antialiased_transition(self):
        source = self.root / 'dark-on-white.png'
        mask_path = self.root / 'hard.png'
        mask = Image.new('L', (100, 80))
        ImageDraw.Draw(mask).polygon([(15, 15), (86, 25), (70, 66), (21, 60)], fill=255)
        mask.save(mask_path)
        original = Image.new('RGB', mask.size, 'white')
        original.paste((35, 55, 68), (0, 0, *mask.size), mask)
        original.save(source)
        out = self.root / 'hard'
        self.run_tool(source, '--out', out, '--mask', mask_path, '--edge-mode', 'opaque',
                      '--strength', '0', '--sharpness', '0')
        with Image.open(out / 'native_enhanced_rgba.png') as image:
            partial_rgb = {pixel[:3] for pixel in image.getdata() if 0 < pixel[3] < 255}
            self.assertEqual(partial_rgb, {(35, 55, 68)})
            self.assertEqual(image.getpixel((35, 25)), (35, 55, 68, 255))

    @unittest.skipUnless(importlib.util.find_spec('cv2'), 'guided contours require OpenCV')
    def test_guided_refinement_restores_omitted_cap_in_both_orientations(self):
        from product_edges import refine_product_mask

        photo = Image.new('RGB', (220, 480), (154, 154, 154))
        seed = Image.new('L', photo.size)
        body = [(57, 30), (158, 30), (143, 350), (133, 360), (84, 360), (74, 350)]
        ImageDraw.Draw(seed).polygon(body, fill=255)
        ImageDraw.Draw(photo).rounded_rectangle((83, 345, 134, 412), radius=9, fill=(167, 166, 164))
        ImageDraw.Draw(photo).polygon(body, fill=(38, 101, 60))
        for rotation in (None, Image.Transpose.ROTATE_90):
            with self.subTest(rotation=rotation):
                src = photo if rotation is None else photo.transpose(rotation)
                mask = seed if rotation is None else seed.transpose(rotation)
                result, report = refine_product_mask(src, mask)
                if rotation is not None:
                    result = result.transpose(Image.Transpose.ROTATE_270)
                self.assertEqual(report['cap_check'], 'recovered-from-edge-evidence')
                self.assertGreater(result.getpixel((108, 405)), 245)
                self.assertEqual(result.getpixel((108, 425)), 0)
                self.assertEqual(result.getpixel((70, 392)), 0)

    @unittest.skipUnless(importlib.util.find_spec('cv2'), 'guided contours require OpenCV')
    def test_guided_refinement_does_not_extend_into_a_table_seam(self):
        from product_edges import refine_product_mask

        photo = Image.new('RGB', (220, 480), (154, 154, 154))
        seed = Image.new('L', photo.size)
        body = [(57, 30), (158, 30), (143, 350), (133, 360), (84, 360), (74, 350)]
        ImageDraw.Draw(seed).polygon(body, fill=255)
        ImageDraw.Draw(photo).polygon(body, fill=(38, 101, 60))
        ImageDraw.Draw(photo).rectangle((0, 410, 219, 479), fill=(176, 176, 176))
        result, report = refine_product_mask(photo, seed)
        self.assertEqual(report['cap_check'], 'check-tapered-end')
        self.assertLess(result.getbbox()[3], 366)
        self.assertEqual(result.getpixel((108, 410)), 0)

    def test_fixed_default_model_resolves_birefnet_general_even_when_other_models_exist(self):
        cache = self.root / '权重 目录'
        cache.mkdir()
        birefnet = cache / 'models' / 'birefnet-general' / 'birefnet-general.onnx'
        other = cache / 'models' / 'birefnet-general-lite' / 'birefnet-general-lite.onnx'
        legacy_u2net = cache / 'u2net.onnx'
        legacy_birefnet = cache / 'birefnet-general.onnx'
        with patch.dict(os.environ, {'U2NET_HOME': str(cache)}):
            other.parent.mkdir(parents=True)
            other.touch()
            legacy_u2net.touch()
            # Even when u2net / birefnet-general-lite exist locally, fixed default stays birefnet-general.
            self.assertEqual(local_product.rembg_model_path(None), ('birefnet-general', birefnet))
            legacy_birefnet.touch()
            self.assertEqual(local_product.rembg_model_path(None), ('birefnet-general', legacy_birefnet))
            birefnet.parent.mkdir(parents=True)
            birefnet.touch()
            self.assertEqual(local_product.rembg_model_path(None), ('birefnet-general', birefnet))
            self.assertEqual(local_product.rembg_model_path('u2net'), ('u2net', legacy_u2net))

    def test_default_model_respects_rembg_home_when_u2net_home_unset(self):
        rembg_home = self.root / 'rembg-home'
        birefnet = rembg_home / 'models' / 'birefnet-general' / 'birefnet-general.onnx'
        birefnet.parent.mkdir(parents=True)
        birefnet.touch()
        env = {k: v for k, v in os.environ.items() if k != 'U2NET_HOME'}
        env['REMBG_HOME'] = str(rembg_home)
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(local_product.rembg_model_path(None), ('birefnet-general', birefnet))

    def test_missing_birefnet_general_auto_downloads_and_cuts_out(self):
        rembg_home = self.root / 'auto-dl-cache'
        expected_path = rembg_home / 'models' / 'birefnet-general' / 'birefnet-general.onnx'

        source = self.root / 'box.png'
        img = Image.new('RGB', (140, 140), (242, 242, 242))
        ImageDraw.Draw(img).rectangle((30, 25, 110, 115), fill=(210, 160, 50))
        img.save(source)

        download_calls = []

        class FakeBirefNetSession:
            def __init__(self):
                self.inner_session = SimpleNamespace(get_providers=lambda: ['CPUExecutionProvider'])
            @classmethod
            def name(cls): return 'birefnet-general'
            @classmethod
            def rembg_home(cls): return str(rembg_home)
            @classmethod
            def download_models(cls, *a, **kw):
                download_calls.append(True)
                expected_path.parent.mkdir(parents=True, exist_ok=True)
                expected_path.write_bytes(b'fake-onnx')
                return str(expected_path)

        fake_mask = Image.new('L', (140, 140), 0)
        ImageDraw.Draw(fake_mask).rectangle((30, 25, 110, 115), fill=255)
        out = self.root / 'auto-dl-out'

        env = {k: v for k, v in os.environ.items() if k != 'U2NET_HOME'}
        env['REMBG_HOME'] = str(rembg_home)
        with (patch.dict(os.environ, env, clear=True),
              patch.object(local_product, '_rembg_session_classes',
                           return_value={'birefnet-general': FakeBirefNetSession}),
              patch('rembg.new_session', return_value=FakeBirefNetSession()) as new_sess,
              patch('rembg.remove', return_value=fake_mask),
              patch('sys.stdout', new=io.StringIO()),
              patch('sys.stderr', new=io.StringIO()),
              patch.object(sys, 'argv', [str(SCRIPT), str(source), '--out', str(out),
                                         '--size', '256', '--strength', '0', '--sharpness', '0'])):
            local_product.main()

        self.assertEqual(len(download_calls), 1)
        self.assertEqual(new_sess.call_args[0][0], 'birefnet-general')
        self.assertTrue(expected_path.is_file())
        report = json.loads((out / 'review.json').read_text(encoding='utf-8'))
        self.assertEqual(report['mask_backend'], 'rembg-birefnet-general')
        self.assertEqual(report['rembg']['model'], 'birefnet-general')

    def test_rejects_non_local_cloud_rembg_model(self):
        class FakeCloudSession:
            @classmethod
            def name(cls): return 'withoutbg'
            @classmethod
            def is_local(cls): return False
        with patch.object(local_product, '_rembg_session_classes', return_value={'withoutbg': FakeCloudSession}):
            with self.assertRaisesRegex(RuntimeError, '远端云服务'):
                local_product.load_rembg_session('withoutbg')

    def test_modern_soft_rembg_preserves_soft_edge_and_decontaminates(self):
        cache = self.root / 'models-cache'
        model_file = cache / 'models' / 'birefnet-general' / 'birefnet-general.onnx'
        model_file.parent.mkdir(parents=True)
        model_file.touch()

        source = self.root / 'bottle.png'
        img = Image.new('RGB', (160, 160), (240, 240, 240))
        ImageDraw.Draw(img).rectangle((40, 30, 120, 130), fill=(40, 110, 75))
        img.save(source)

        class FakeSession:
            def __init__(self):
                self.inner_session = SimpleNamespace(get_providers=lambda: ['CPUExecutionProvider'])
            @classmethod
            def name(cls): return 'birefnet-general'
            @classmethod
            def download_models(cls, *a, **kw): return str(model_file)

        fake_mask = Image.new('L', (160, 160), 2)  # faint 2/255 sigmoid noise on background
        draw = ImageDraw.Draw(fake_mask)
        draw.rectangle((40, 30, 120, 130), fill=255)
        draw.rectangle((39, 30, 39, 130), fill=128)  # soft AA transition

        args = SimpleNamespace(
            backend='auto', model=None, device='auto', threads=0, download_models=True,
            post_process_mask=False, alpha_matting=False, am_fg=240, am_bg=10, am_erode=10,
            vitmatte=False, vitmatte_model='small-distinctions-646', decontaminate=False,
            mask=None, finish_recipe=None, rect=None, neutral_rect=None, edge_mode='auto',
            no_cap_recovery=False, contract=0, feather=0, matte_blackpoint=0, matte_whitepoint=255,
            strength=0.0, sharpness=0.0, size=256, fill=.96, keep_tilt=True, rotate=None,
            keep_stains=True, stain_point=[], upscale_limit=2.0,
        )
        out = self.root / 'out-modern'
        env = {k: v for k, v in os.environ.items() if k != 'U2NET_HOME'}
        env['REMBG_HOME'] = str(cache)
        with (patch.dict(os.environ, env, clear=True),
              patch.object(local_product, '_rembg_session_classes',
                           return_value={'birefnet-general': FakeSession}),
              patch('rembg.new_session', return_value=FakeSession()),
              patch('rembg.remove', return_value=fake_mask)):
            summary = local_product.process_single(source, out, args, session_cache={})
        self.assertEqual(summary['method'], 'rembg-birefnet-general')
        report = json.loads((out / 'review.json').read_text(encoding='utf-8'))
        self.assertEqual(report['edge']['mode'], 'preserve')
        self.assertEqual(report['edge']['decontaminate_method'], 'pymatting-ml')
        self.assertEqual(report['rembg']['model'], 'birefnet-general')
        with Image.open(out / 'mask.png') as saved_mask:
            self.assertEqual(saved_mask.getpixel((0, 0)), 0)
            self.assertEqual(saved_mask.getpixel((39, 80)), 128)
            self.assertEqual(saved_mask.getpixel((80, 80)), 255)

    def test_batch_mode_reuses_rembg_session_and_deduplicates_stems(self):
        cache = self.root / 'batch-cache'
        model_file = cache / 'models' / 'birefnet-general' / 'birefnet-general.onnx'
        model_file.parent.mkdir(parents=True)
        model_file.touch()

        dir_a = self.root / 'dir_a'
        dir_b = self.root / 'dir_b'
        dir_a.mkdir()
        dir_b.mkdir()
        src_a = dir_a / 'item.png'
        src_b = dir_b / 'item.png'
        for p, color in ((src_a, (60, 120, 80)), (src_b, (150, 70, 50))):
            im = Image.new('RGB', (120, 120), (245, 245, 245))
            ImageDraw.Draw(im).rectangle((30, 20, 90, 100), fill=color)
            im.save(p)

        class FakeBirefSession:
            def __init__(self):
                self.inner_session = SimpleNamespace(get_providers=lambda: ['CPUExecutionProvider'])
            @classmethod
            def name(cls): return 'birefnet-general'
            @classmethod
            def download_models(cls, *a, **kw): return str(model_file)

        fake_mask = Image.new('L', (120, 120), 0)
        ImageDraw.Draw(fake_mask).rectangle((30, 20, 90, 100), fill=255)
        out = self.root / 'batch-out'
        env = {k: v for k, v in os.environ.items() if k != 'U2NET_HOME'}
        env['REMBG_HOME'] = str(cache)
        with (patch.dict(os.environ, env, clear=True),
              patch.object(local_product, '_rembg_session_classes',
                           return_value={'birefnet-general': FakeBirefSession}),
              patch('rembg.new_session', return_value=FakeBirefSession()) as new_sess,
              patch('rembg.remove', return_value=fake_mask),
              patch('sys.stdout', new=io.StringIO()),
              patch.object(sys, 'argv', [str(SCRIPT), str(src_a), str(src_b), '--out', str(out),
                                         '--size', '256', '--strength', '0', '--sharpness', '0'])):
            local_product.main()

        self.assertEqual(new_sess.call_count, 1)
        self.assertTrue((out / 'item' / 'white.png').is_file())
        self.assertTrue((out / 'item_2' / 'white.png').is_file())

    def test_select_ort_providers_prefers_gpu_in_auto_and_skips_coreml(self):
        with patch('onnxruntime.get_available_providers',
                   return_value=['CoreMLExecutionProvider', 'CPUExecutionProvider']):
            self.assertEqual(local_product.select_ort_providers('auto'), ['CPUExecutionProvider'])
            self.assertEqual(local_product.select_ort_providers('coreml'),
                             ['CoreMLExecutionProvider', 'CPUExecutionProvider'])
        with patch('onnxruntime.get_available_providers',
                   return_value=['CUDAExecutionProvider', 'CPUExecutionProvider']):
            self.assertEqual(local_product.select_ort_providers('auto'),
                             ['CUDAExecutionProvider', 'CPUExecutionProvider'])

    def test_missing_weights_reports_expected_path_without_creating_output(self):
        source = self.root / '商品 原照.png'
        Image.new('RGB', (100, 80), 'white').save(source)
        out = self.root / '白底 输出'
        cache = self.root / '空 模型目录'
        result = self.run_tool(source, '--out', out, '--backend', 'rembg', '--no-download-models',
                               ok=False, env={**os.environ, 'U2NET_HOME': str(cache)})
        self.assertIn(str(cache / 'models' / 'birefnet-general' / 'birefnet-general.onnx'), result.stderr)
        self.assertFalse(cache.exists())
        self.assertFalse(out.exists())

    @unittest.skipUnless(os.environ.get('PRODUCT_RUN_MODEL_TESTS') == '1', 'requires prepared u2netp weights')
    def test_cpu_model_exports_matching_white_and_transparent_pngs(self):
        source = self.root / '商品 原照.png'
        out = self.root / '白底 输出'
        original = Image.new('RGB', (512, 512), '#e9e9e9')
        draw = ImageDraw.Draw(original)
        draw.rounded_rectangle((75, 180, 437, 340), radius=20, fill='#f1b91e', outline='#7e391c', width=8)
        draw.ellipse((160, 220, 330, 290), fill='#941f1f')
        original.save(source)
        result = self.run_tool(source, '--out', out, '--strength', 0, '--sharpness', 0,
                               '--backend', 'rembg', '--model', 'u2netp')
        self.assertEqual(Path(json.loads(result.stdout)['transparent']), out / 'transparent.png')
        report = json.loads((out / 'review.json').read_text(encoding='utf-8'))
        self.assertEqual(report['mask_backend'], 'rembg-u2netp')
        with Image.open(out / 'native_enhanced_rgba.png') as native:
            # Guided refinement can replace mixed-color pixels at the edge.
            # With grading disabled all fully opaque pixels still match the photo.
            difference = ImageChops.difference(native.convert('RGB'), original.crop(report['subject_bbox']))
            opaque = native.getchannel('A').point(lambda value: 255 if value == 255 else 0)
            solid_difference = Image.new('RGB', native.size)
            solid_difference.paste(difference, mask=opaque)
            self.assertIsNone(solid_difference.getbbox())
        with Image.open(out / 'transparent.png') as transparent, Image.open(out / 'white.png') as white:
            self.assertEqual(transparent.size, (1440, 1440))
            alpha = transparent.getchannel('A')
            self.assertEqual(alpha.getpixel((0, 0)), 0)
            self.assertGreater(alpha.getpixel((720, 720)), 245)
            expected = Image.new('RGB', transparent.size, 'white')
            expected.paste(transparent, mask=alpha)
            self.assertEqual(white.tobytes(), expected.tobytes())

    @unittest.skipUnless(importlib.util.find_spec('cv2'), 'reference palettes require OpenCV')
    def test_default_run_and_remasking_keep_the_matching_palette(self):
        install = self.root / 'skill'
        scripts = install / 'scripts'
        examples = install / 'examples'
        scripts.mkdir(parents=True)
        examples.mkdir()
        for script in SCRIPT.parent.glob('*.py'):
            shutil.copyfile(script, scripts / script.name)
        source = self.root / 'original.png'
        Image.new('RGB', (100, 80), (120, 80, 50)).save(source)
        recipe = examples / 'confirmed.json'
        recipe.write_text(json.dumps({
            'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'auto_apply': True,
            'outline': [[25, 10], [75, 10], [75, 70], [25, 70]],
            'palette': [{'source': [120, 80, 50], 'target': [222, 170, 80]}],
        }), encoding='utf-8')
        mask_path = self.root / 'updated-mask.png'
        mask = Image.new('L', (100, 80))
        ImageDraw.Draw(mask).rectangle((30, 15, 70, 65), fill=255)
        mask.save(mask_path)

        for name, args, backend, method in (
            ('default', [], 'source-traced-outline', 'reference-palette'),
            ('remasked', ['--mask', str(mask_path)], 'user-mask', 'reference-palette'),
            ('keep-color', ['--strength', '0'], 'source-traced-outline', 'preserve-exposure-and-color'),
        ):
            with self.subTest(name=name):
                out = self.root / name
                result = subprocess.run(
                    [sys.executable, '-X', 'utf8', str(scripts / SCRIPT.name), str(source), '--out', str(out), *args],
                    capture_output=True, encoding='utf-8',
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads((out / 'review.json').read_text(encoding='utf-8'))
                self.assertEqual(Path(report['finish_recipe']), recipe.resolve())
                self.assertEqual(report['mask_backend'], backend)
                self.assertEqual(report['tone']['method'], method)

if __name__=='__main__': unittest.main()
