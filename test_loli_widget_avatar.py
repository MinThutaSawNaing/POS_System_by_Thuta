"""The floating Loli chat head and panel header must use the current avatar.

The assistant had two avatar <img> tags pointing at the old PNG
(public/photos/loli-logo.png). Replacing the artwork is only real if both
places point at the new asset AND the asset is actually served, so both halves
are asserted here.
"""

import unittest
from pathlib import Path

from app import app

ROOT = Path(__file__).resolve().parent
NEW_AVATAR_URL = "/public/AI%20LOGO/loliAiAssistant.svg"


class LoliAvatarTests(unittest.TestCase):
    def setUp(self):
        self.widget = (ROOT / 'templates' / 'ai_agent_widget.html').read_text(encoding='utf-8')

    def test_chat_head_and_header_use_the_new_avatar(self):
        self.assertEqual(self.widget.count(NEW_AVATAR_URL), 2)

    def test_old_logo_is_no_longer_referenced(self):
        self.assertNotIn('loli-logo.png', self.widget)

    def test_new_avatar_file_exists(self):
        asset = ROOT / 'public' / 'AI LOGO' / 'loliAiAssistant.svg'
        self.assertTrue(asset.is_file(), f"missing avatar asset: {asset}")
        self.assertIn('<svg', asset.read_text(encoding='utf-8'))

    def test_new_avatar_is_served(self):
        with app.test_client() as client:
            response = client.get(NEW_AVATAR_URL)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'<svg', response.data[:400])

    def test_agent_state_animation_assets_exist_are_served_and_compact(self):
        state_dir = ROOT / 'public' / 'AI Agent States Animations'
        filenames = (
            'winterarc_thinking_1x1.svg',
            'winterarc_executing_1x1.svg',
            'winterarc_retrying_1x1.svg',
            'winterarc_error_1x1.svg',
        )
        self.assertIn('/public/AI%20Agent%20States%20Animations/', self.widget)
        self.assertIn('.loli-state-icon { width:24px; height:24px;', self.widget)
        self.assertIn('.loli-error__icon { width:22px; height:22px;', self.widget)
        self.assertIn('.loli-header__state { width:20px; height:20px;', self.widget)
        self.assertIn('.loli-chat-head__state {', self.widget)
        # Loli's avatar image must remain permanent and never be swapped while running.
        self.assertNotIn('headerAvatarImg.src', self.widget)
        # Mobile input bar reliability guards.
        self.assertIn('!event.isComposing', self.widget)
        self.assertIn('touch-action:manipulation', self.widget)
        with app.test_client() as client:
            for name in filenames:
                with self.subTest(asset=name):
                    self.assertIn(name, self.widget)
                    asset = state_dir / name
                    self.assertTrue(asset.is_file(), f"missing state animation: {asset}")
                    self.assertIn('<svg', asset.read_text(encoding='utf-8'))
                    response = client.get(f'/public/AI%20Agent%20States%20Animations/{name}')
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(b'<svg', response.data[:400])


if __name__ == "__main__":
    unittest.main()
