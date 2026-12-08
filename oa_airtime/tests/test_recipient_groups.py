from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestRecipientGroups(OaAirtimeTestCommon):
    def _group(self, name="Field sales"):
        return self.env["oa.recipient.group"].create({"name": name, "organization_id": self.organization.id})

    def test_csv_import_normalizes_numbers_and_is_all_or_nothing(self):
        group = self._group()
        group._replace_from_csv(
            "name,msisdn,product_code,amount\n"
            "Jane,+254 700-000-001,TEST_AIRTIME,100\n"
            ",254700000002,TEST_AIRTIME,50\n"
        )
        self.assertEqual(group.line_ids.mapped("msisdn"), ["254700000001", "254700000002"])
        self.assertEqual(group.line_ids[0].name, "Jane")
        self.assertEqual(group.total_amount, 150.0)

        for bad_file, message in (
            ("msisdn,product_code,amount\n254700000003,NOPE,10\n", "Row 2"),
            ("msisdn,product_code,amount\n254700000003,TEST_AIRTIME,1\n", "at least"),
            ("msisdn,product_code,amount\n254700000003,TEST_AIRTIME,10\n254700000003,TEST_AIRTIME,10\n", "twice"),
            ("phone,amount\n254700000003,10\n", "missing"),
        ):
            with self.assertRaisesRegex(UserError, message):
                group._replace_from_csv(bad_file)
            self.assertEqual(len(group.line_ids), 2, "a bad file leaves the group untouched")

    def test_add_recipient_rejects_duplicates_and_bad_numbers(self):
        group = self._group()
        group._add_recipient("Jane", "254700000001", self.product, 100)
        with self.assertRaisesRegex(UserError, "already in this group"):
            group._add_recipient("Jane again", "254 700 000 001", self.product, 100)
        with self.assertRaisesRegex(UserError, "valid phone number"):
            group._add_recipient("", "07abc", self.product, 100)

    def test_save_a_send_as_a_group(self):
        batch = self._make_batch(amount=75.0, msisdn="254700000009")
        group = self.env["oa.recipient.group"]._create_from_batch(batch, "From last send")
        self.assertEqual(group.line_ids.mapped("msisdn"), ["254700000009"])
        self.assertEqual(group.line_ids.amount, 75.0)

    def test_schedule_sends_the_group_as_it_is_on_each_run(self):
        self._topup(150.0)
        group = self._group()
        group._add_recipient("Jane", "254700000001", self.product, 100)
        schedule = self.env["oa.disbursement.schedule"].create(
            {
                "name": "Monthly field sales",
                "organization_id": self.organization.id,
                "group_id": group.id,
                "next_run_at": fields.Datetime.now() - timedelta(minutes=1),
            }
        )
        group._add_recipient("Tom", "254700000002", self.product, 50)  # added after the schedule was made
        schedule._cron_generate_due_batches()
        batch = self.env["oa.disbursement.batch"].search([("schedule_id", "=", schedule.id)])
        self.assertEqual(len(batch), 1)
        self.assertEqual(batch.recipient_group_id, group)
        self.assertEqual(sorted(batch.line_ids.mapped("msisdn")), ["254700000001", "254700000002"])
        # Nobody has to start it: a scheduled send goes out by itself.
        self.assertEqual(batch.state, "processing")
        self.assertEqual(set(batch.line_ids.mapped("state")), {"pending"})

    def test_scheduled_send_that_needs_approval_waits_for_it(self):
        self._topup(150.0)
        self.organization.approval_required = True
        group = self._group()
        group._add_recipient("Jane", "254700000001", self.product, 100)
        schedule = self.env["oa.disbursement.schedule"].create(
            {
                "name": "Needs approval",
                "organization_id": self.organization.id,
                "group_id": group.id,
                "next_run_at": fields.Datetime.now() - timedelta(minutes=1),
            }
        )
        schedule._cron_generate_due_batches()
        batch = self.env["oa.disbursement.batch"].search([("schedule_id", "=", schedule.id)])
        self.assertEqual(batch.state, "pending_approval")

    def test_schedule_skips_a_run_the_wallet_cant_cover(self):
        group = self._group()
        group._add_recipient("Jane", "254700000001", self.product, 100)
        due = fields.Datetime.now() - timedelta(minutes=1)
        schedule = self.env["oa.disbursement.schedule"].create(
            {"name": "Unfunded", "organization_id": self.organization.id, "group_id": group.id, "next_run_at": due}
        )
        schedule._cron_generate_due_batches()
        self.assertFalse(self.env["oa.disbursement.batch"].search([("schedule_id", "=", schedule.id)]))
        self.assertGreater(schedule.next_run_at, due)

    def test_empty_group_skips_the_run_instead_of_failing(self):
        group = self._group()
        schedule = self.env["oa.disbursement.schedule"].create(
            {
                "name": "Empty",
                "organization_id": self.organization.id,
                "group_id": group.id,
                "next_run_at": fields.Datetime.now() - timedelta(minutes=1),
            }
        )
        before = schedule.next_run_at
        schedule._cron_generate_due_batches()
        self.assertFalse(self.env["oa.disbursement.batch"].search([("schedule_id", "=", schedule.id)]))
        self.assertGreater(schedule.next_run_at, before)

    def test_group_used_by_an_active_schedule_cannot_be_deleted(self):
        group = self._group()
        schedule = self.env["oa.disbursement.schedule"].create(
            {
                "name": "Weekly",
                "organization_id": self.organization.id,
                "group_id": group.id,
                "next_run_at": fields.Datetime.now() + timedelta(days=1),
            }
        )
        with self.assertRaisesRegex(UserError, "Weekly"):
            group._archive_if_unused()
        schedule.active = False
        group._archive_if_unused()
        self.assertFalse(group.active)
        self._group("Field sales")  # the name is free again
