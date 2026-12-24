# License AGPL-3.0-or-later
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.addons.queue_job.exception import FailedJobError, RetryableJobError
from odoo.addons.queue_job.tests.common import trap_jobs

from ..processing import FAMILIES


@tagged("post_install", "-at_install")
class TestProcessing(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.settings = cls.env["cc.processing"].sudo()
        cls.box, cls.other = cls.env["cc.inbox"].sudo().create(
            [{"name": "Queue one"}, {"name": "Queue two"}]
        )

    def setUp(self):
        super().setUp()
        providers = patch.object(
            type(self.box), "_cc_processing_providers",
            return_value={
                "demo": ("Demo", tuple(FAMILIES)),
                "limited": ("Limited", ("inbound",)),
                "empty": ("Empty", ()),
            },
        )
        providers.start()
        self.addCleanup(providers.stop)

    def test_profiles(self):
        self.assertEqual(len(FAMILIES), 8)
        self.assertEqual(self.settings._selection_provider(), [("demo", "Demo"), ("limited", "Limited")])
        self.assertFalse(self.box._cc_uses_queue("demo", "media"))
        with trap_jobs() as trap:
            for profile, expected in [
                ("balanced", set(FAMILIES) - {"inbound", "health"}),
                ("async", set(FAMILIES)),
                ("custom", {"health"}),
                ("sync", set()),
            ]:
                self.settings._set_profile("demo", profile, ["health"] if profile == "custom" else [])
                for box in (self.box, self.other):
                    actual = {key for key in FAMILIES if box._cc_uses_queue("demo", key)}
                    self.assertEqual(actual, expected)
                self.assertFalse(self.box._cc_uses_queue("limited", "inbound"))
            self.assertFalse(self.box._cc_enqueue("demo", "outbound", 1))
            trap.assert_jobs_count(0)

    def test_settings(self):
        self.settings._set_profile("limited", "async")
        with self.assertRaises(ValidationError):
            self.settings._set_profile("limited", "custom", ["media"])
        form = self.settings.new({"provider": "limited"})
        form._onchange_provider()
        self.assertTrue(form.show_inbound and form.inbound)
        self.assertFalse(form.show_media or form.media)
        self.assertFalse(self.box._cc_uses_queue("limited", "media"))
        form.profile = "custom"
        form.inbound = False
        form.action_save()
        self.assertFalse(self.box._cc_uses_queue("limited", "inbound"))
        form.action_restore()
        self.assertTrue(self.box._cc_uses_queue("limited", "inbound"))
        manager = new_test_user(self.env, login="cc_queue_manager", groups="contact_center.group_manager")
        with self.assertRaises(AccessError):
            self.settings.with_user(manager)._set_profile("demo", "async")
        with self.assertRaises(AccessError):
            self.settings.with_user(manager).create({"provider": "demo", "profile": "async"})

    def test_pending_job_keeps_route(self):
        self.settings._set_profile("demo", "balanced")
        with patch.object(type(self.box), "_cc_execute") as execute, trap_jobs() as trap:
            box = self.box.with_context(queue_job__no_delay=True, private_value="private")
            for family in ("outbound", "media"):
                self.assertTrue(box._cc_enqueue("demo", family, 71))
                trap.assert_enqueued_job(
                    self.box._cc_run_job, args=("demo", family, 71),
                    properties={
                        "channel": "root.contact_center",
                        "priority": 5 if family == "media" else 10,
                        "identity_key": f"cc:demo:{family}:{self.box.id}:71",
                    },
                )
            trap.assert_jobs_count(2)
            for job in trap.enqueued_jobs:
                self.assertNotIn("private_value", job.env.context)
            execute.assert_not_called()
            self.settings._set_profile("demo", "sync")
            trap.perform_enqueued_jobs()
            self.assertEqual(execute.call_count, 2)
            self.assertEqual(execute.call_args_list[0].args, ("demo", "media", 71))
            self.assertEqual(execute.call_args_list[1].args, ("demo", "outbound", 71))

    def test_revalidation_and_uncertain_delivery(self):
        self.settings._set_profile("demo", "async")
        with self.assertRaises(ValidationError):
            self.box._cc_enqueue("demo", "media", "payload")
        with patch.object(type(self.box), "_cc_execute", side_effect=RetryableJobError("private")) as execute:
            with self.assertRaises(FailedJobError) as caught:
                self.box._cc_run_job("demo", "outbound", 3)
            self.assertNotIn("private", str(caught.exception))
            with self.assertRaises(FailedJobError):
                self.box._cc_run_job("limited", "media", 3)
            self.box.active = False
            with self.assertRaises(FailedJobError):
                self.box._cc_run_job("demo", "outbound", 3)
            execute.assert_called_once_with("demo", "outbound", 3)

    def test_operator_is_not_elevated_by_sudo(self):
        actor = new_test_user(self.env, login="cc_queue_user", groups="contact_center.group_agent")
        self.settings._set_profile("demo", "balanced")
        with trap_jobs() as trap:
            box = self.box.with_user(actor).sudo().with_context(queue_job__no_delay=True, marker="secret")
            self.assertTrue(box._cc_enqueue("demo", "outbound", 10))
            job, = trap.enqueued_jobs
            self.assertEqual(job.env.uid, actor.id)
            self.assertFalse(job.env.su)
            self.assertNotIn("marker", job.env.context)
