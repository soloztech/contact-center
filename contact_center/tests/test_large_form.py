# License AGPL-3.0-or-later
from contextlib import closing
from io import BytesIO
from unittest import skipUnless

from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.test import EnvironBuilder

from odoo.tests.common import TransactionCase

from .. import controllers


@skipUnless(controllers._WERKZEUG_202, "Werkzeug 2.0.2 only")
class TestLargeForm(TransactionCase):
    def test_local_parser_preserves_form_and_boundaries(self):
        data = b"\r" + b"x" * (2 * 1024 * 1024) + b"\r\nend"
        for delta in (-1, 0):
            with closing(EnvironBuilder(method="POST", data={
                "csrf_token": "example", "file": (BytesIO(data), "lab.pdf"),
            })) as body:
                env = body.get_environ()
                maximum = int(env["CONTENT_LENGTH"]) + delta
                parser = controllers._UploadParser(max_content_length=maximum,
                                                   max_form_memory_size=maximum)
                if delta:
                    with self.assertRaises(RequestEntityTooLarge):
                        parser.parse_from_environ(env)
                else:
                    stream, fields, files = parser.parse_from_environ(env)
                    with closing(files["file"]) as upload:
                        self.assertEqual(upload.read(), data)
                    self.assertEqual(fields["csrf_token"], "example")
                    self.assertEqual(stream.read(), b"")
        self.assertNotEqual(controllers._UploadParser.parse_functions["multipart/form-data"],
                            controllers.FormDataParser.parse_functions["multipart/form-data"])
