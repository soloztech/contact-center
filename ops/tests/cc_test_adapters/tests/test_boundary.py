# License AGPL-3.0-or-later
"""The optional addons own their schema. Executable WhatsApp code belongs to the bridge."""
import ast
from pathlib import Path
from odoo.modules.module import get_module_path
from odoo.tests.common import BaseCase


class TestBridgeBoundary(BaseCase):
    def test_provider_addons_are_declarations(self):
        for key in ("waha", "wuzapi", "evolution"):
            addon = Path(get_module_path("contact_center_whatsapp_" + key))
            manifest = ast.literal_eval((addon / "__manifest__.py").read_text(encoding="utf-8"))
            self.assertEqual(manifest["depends"], ["contact_center_whatsapp"])
            self.assertFalse(manifest.get("assets"))
            for source in addon.rglob("*.py"):
                if "tests" in source.relative_to(addon).parts:
                    continue
                tree = ast.parse(source.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    self.assertNotIsInstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda), str(source))
                    if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("odoo.addons."):
                        self.assertEqual(node.module.split(".")[2], "contact_center_whatsapp", str(source))
