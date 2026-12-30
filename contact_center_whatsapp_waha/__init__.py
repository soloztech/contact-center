# License AGPL-3.0-or-later
from functools import partial

from odoo.addons.contact_center_whatsapp.config import deactivate
from . import models

uninstall_hook = partial(deactivate, provider=models.Connection._provider)
