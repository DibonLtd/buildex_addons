from datetime import timedelta

from odoo import fields
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestSchedule(OaAirtimeTestCommon):
    def test_import_template_lines_from_csv(self):
        schedule = self.env["oa.disbursement.schedule"].create(
            {
                "name": "Monthly Payroll Airtime",
                "organization_id": self.organization.id,
                "recurrence": "monthly",
                "next_run_at": fields.Datetime.now(),
            }
        )
        csv_content = (
            "msisdn,product_code,amount,currency\n"
            "254700000021,TEST_AIRTIME,50,KES\n"
            "254700000022,TEST_AIRTIME,75,KES\n"
        )
        schedule.import_template_lines_from_csv(csv_content)
        self.assertEqual(len(schedule.template_line_ids), 2)
        self.assertEqual(schedule.template_line_ids[0].product_id, self.product)

    def test_due_schedule_generates_batch_exactly_once_per_tick(self):
        self._topup(1000.0)
        schedule = self.env["oa.disbursement.schedule"].create(
            {
                "name": "Weekly Bonus Airtime",
                "organization_id": self.organization.id,
                "recurrence": "weekly",
                "next_run_at": fields.Datetime.now(),
            }
        )
        schedule.import_template_lines_from_csv(
            "msisdn,product_code,amount,currency\n254700000031,TEST_AIRTIME,20,KES\n"
        )
        original_run_at = schedule.next_run_at
        schedule_model = self.env["oa.disbursement.schedule"]
        schedule_model._cron_generate_due_batches()
        batches_after_first_tick = self.env["oa.disbursement.batch"].search(
            [("schedule_id", "=", schedule.id)]
        )
        self.assertEqual(len(batches_after_first_tick), 1)

        # Simulate a second worker picking up the exact same tick (identical next_run_at) before this
        # one's _advance_next_run() took effect — the tick_key's idempotency key must block a duplicate.
        schedule.write({"next_run_at": original_run_at})
        schedule_model._cron_generate_due_batches()
        batches_after_second_tick = self.env["oa.disbursement.batch"].search(
            [("schedule_id", "=", schedule.id)]
        )
        self.assertEqual(len(batches_after_second_tick), 1)

    def _csv_schedule(self, **values):
        schedule = self.env["oa.disbursement.schedule"].create(
            {
                "name": "Field team",
                "organization_id": self.organization.id,
                "recurrence": "daily",
                "next_run_at": fields.Datetime.now() + timedelta(hours=2),
                **values,
            }
        )
        schedule.import_template_lines_from_csv("msisdn,product_code,amount\n254700000041,TEST_AIRTIME,20\n")
        return schedule

    def test_resume_skips_runs_missed_while_paused(self):
        schedule = self._csv_schedule(next_run_at=fields.Datetime.now() - timedelta(days=3, hours=1))
        schedule._pause()
        self.assertTrue(schedule.paused_at)
        schedule._resume()
        self.assertTrue(schedule.active)
        self.assertFalse(schedule.paused_at)
        self.assertGreater(schedule.next_run_at, fields.Datetime.now())
        self.assertLess(schedule.next_run_at, fields.Datetime.now() + timedelta(days=1))
        self.assertFalse(schedule.batch_ids)

    def test_resume_keeps_a_next_run_still_to_come(self):
        schedule = self._csv_schedule()
        planned = schedule.next_run_at
        schedule._pause()
        schedule._resume()
        self.assertEqual(schedule.next_run_at, planned)

    def test_last_run_says_how_it_went_including_skips(self):
        schedule = self._csv_schedule(next_run_at=fields.Datetime.now())
        self.assertIsNone(schedule._last_run())
        schedule._cron_generate_due_batches()
        self.assertEqual(schedule._last_run()["label"], "Skipped · not enough funds")
        self.assertFalse(schedule._last_run()["batch"])

        self._topup(100.0)
        schedule.next_run_at = fields.Datetime.now() - timedelta(minutes=1)  # a different run than the first
        schedule._cron_generate_due_batches()
        last = schedule._last_run()
        self.assertEqual(last["batch"], schedule.batch_ids)
        self.assertEqual(last["label"], "Sending · 0/1")
        schedule.batch_ids.line_ids.write({"state": "success"})
        schedule.batch_ids.state = "completed"
        self.assertEqual(schedule._last_run()["label"], "1/1 sent")
        self.assertEqual(len(schedule._runs()), 2)

    def test_run_now_sends_once_and_keeps_the_next_run(self):
        self._topup(100.0)
        schedule = self._csv_schedule()
        planned = schedule.next_run_at
        batch, skipped, _message = schedule._run_now("nonce-1")
        self.assertTrue(batch)
        self.assertIsNone(skipped)
        self.assertEqual(schedule.next_run_at, planned)
        # A double-click sends nothing more.
        again, skipped, _message = schedule._run_now("nonce-1")
        self.assertFalse(again)
        self.assertEqual(skipped, "already_sent")
        self.assertEqual(len(schedule.batch_ids), 1)
        self.assertTrue(schedule._last_run()["manual"])

    def test_duplicate_is_a_paused_copy_with_the_same_recipients(self):
        schedule = self._csv_schedule()
        copy = schedule._duplicate()
        self.assertEqual(copy.name, "Field team (copy)")
        self.assertFalse(copy.active)
        self.assertEqual(copy.template_line_ids.mapped("msisdn"), ["254700000041"])
        self.assertEqual(len(schedule.template_line_ids), 1)

    def test_delete_keeps_a_schedule_that_already_ran(self):
        unused = self._csv_schedule()
        unused._delete()
        self.assertFalse(unused.exists())

        self._topup(100.0)
        used = self._csv_schedule()
        used._run_now("nonce-2")
        used._delete()
        self.assertTrue(used.exists())
        self.assertFalse(used.active)
        self.assertTrue(used.deleted_at)
