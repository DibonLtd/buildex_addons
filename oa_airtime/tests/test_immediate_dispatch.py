from unittest.mock import patch

from odoo.tests import tagged

from odoo.addons.oa_airtime.models.oa_disbursement_dispatcher import OaDisbursementDispatcher
from odoo.addons.oa_airtime.models.oa_telco_adapter import OaTelcoAdapter

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestImmediateDispatch(OaAirtimeTestCommon):
    def setUp(self):
        super().setUp()
        aggregator = self.env["oa.telco.aggregator"].create(
            {"name": "Fake", "code": "FAKE", "adapter_model": "oa.telco.adapter"}
        )
        self.credential = self.env["oa.telco.credential"].create({"aggregator_id": aggregator.id})

    def test_starting_a_send_dispatches_it_once_committed(self):
        self._topup(100.0)
        batch = self._make_batch(amount=100.0)
        batch.action_submit()
        batch.action_start_processing()
        hooks = [func.__qualname__ for func in self.env.cr.postcommit._funcs]
        self.assertIn("OaDisbursementDispatcher._dispatch_batches_after_commit.<locals>.dispatch", hooks)

    def test_dispatching_some_batches_leaves_the_others_to_the_cron(self):
        self._topup(200.0)
        first = self._make_batch(amount=100.0)
        second = self._make_batch(amount=100.0, msisdn="254700000098")
        (first | second).action_submit()
        (first | second).action_start_processing()

        sent = []
        credential = self.credential

        def fake_send(adapter, credential, lines, idempotency_keys):
            sent.extend(lines.ids)
            return {line.id: {"outcome": "success"} for line in lines}

        with (
            patch.object(OaTelcoAdapter, "send", fake_send),
            patch.object(OaDisbursementDispatcher, "_resolve_credential", lambda dispatcher, line: credential),
            patch.object(self.env.cr, "commit", lambda: None),
        ):
            self.env["oa.disbursement.dispatcher"]._dispatch_due_lines(first.ids, max_chunks=1)

        self.assertEqual(sent, first.line_ids.ids)
        self.assertEqual(first.line_ids.state, "success")
        self.assertEqual(second.line_ids.state, "pending")
