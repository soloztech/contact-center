# License AGPL-3.0-or-later
"""The optional addons own their schema. Executable WhatsApp code belongs to the bridge."""
import ast
from pathlib import Path
from xml.etree import ElementTree

from odoo.modules.module import get_module_path
from odoo.tests.common import BaseCase


PROVIDERS = ("waha", "wuzapi", "evolution")


class TestBridgeBoundary(BaseCase):
    def test_provider_addons_are_declarations(self):
        for key in PROVIDERS:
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
                    if not isinstance(node, (ast.Import, ast.ImportFrom)):
                        continue
                    prefix = node.module + "." if isinstance(node, ast.ImportFrom) and node.module else ""
                    for alias in node.names:
                        module = prefix + alias.name
                        if module.startswith("odoo.addons."):
                            parts = module.split(".")
                            self.assertEqual(parts[2], "contact_center_whatsapp", module)
                            if len(parts) > 3 and parts[3] in PROVIDERS:
                                self.assertEqual(parts[3], key, module)

    def test_provider_views_and_shortcuts_are_local(self):
        for key in PROVIDERS:
            addon = Path(get_module_path("contact_center_whatsapp_" + key))
            data = ElementTree.Element("data")
            for source in addon.rglob("*.xml"):
                if "tests" not in source.relative_to(addon).parts:
                    data.append(ElementTree.parse(source).getroot())
            self.assertFalse(data.findall(".//function"), key)
            shortcuts = set()
            for view in data.iterfind(".//record[@model='ir.ui.view']"):
                model = view.findtext("field[@name='model']", "")
                self.assertTrue(model.startswith(f"cc.{key}."), (key, view.get("id"), model))
                shortcuts.add(f"action = model._technical_list('{addon.name}.{view.get('id')}')")

            # A technical shortcut may delegate to the core for its own views only.
            actions = set()
            for item in data.iter("record"):
                model = item.get("model", "")
                if model.startswith("ir.actions."):
                    self.assertEqual(model, "ir.actions.server", key)
                    target = item.find("field[@name='model_id']")
                    self.assertEqual(target.get("ref"), "contact_center.model_cc_inbox", key)
                    code = item.findtext("field[@name='code']", "").strip()
                    self.assertIn(ast.unparse(ast.parse(code)), shortcuts, key)
                    actions.add(item.get("id"))
            for menu in data.iterfind(".//menuitem[@action]"):
                self.assertIn(menu.get("action"), actions, (key, menu.get("id")))
            for ref in data.iterfind(".//record[@model='ir.ui.menu']/field[@name='action']"):
                self.assertIn(ref.get("ref"), actions, key)
