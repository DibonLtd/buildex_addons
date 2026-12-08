# Test Steps

## 1. Access
1. Login as admin → `Settings > Users & Companies > Users` → open your user → `Access Rights` tab → check **Super Admin** under Airtime Disbursement → Save → reload page.
2. Confirm: **Airtime Disbursement** app tile shows on home screen.

## 2. Backend setup
3. `Airtime Disbursement > Configuration > Organizations` → open **Demo Retailer** (code `DEMOORG`). Demo data auto-creates this org, a funded wallet (50,000 KES), with approval switched on, on every fresh install — skip straight to step 8. (No `Demo Retailer`? See the fallback below.)
8. On the organization → click **Invite Member** (header button) → invite **two** people, role = `agent`: a requester and an approver. Then on the **Members** tab tick **Approver** for the second one.

<details>
<summary>No demo data? (e.g. testing on Production, or demo data was disabled) — set up manually</summary>

3. `Configuration > Organizations > New` → name, unique code, contact, currency `KES`.
4. `Wallets & Ledger > Wallets > New` → link the organization.
5. Fund the wallet: open the wallet → click **Top Up** → enter an amount → confirm.
6. On the organization → **Approvals** tab → tick **Approval Required**, leave the minimum at 0.
</details>

## 3. Portal (self-service)
9. Check the invite email (Odoo.sh shell `mutt`, or `Settings > Technical > Email > Emails`) → open the "set your password" link → set a password → log in as them in a private window.
10. As the requester, go to `/my/wallet` → enter an amount and a payment reference (any text, e.g. `TEST123`) → **Request Top-Up**. Confirm it shows **Awaiting Approval** and the balance hasn't changed.
10a. As admin: `Airtime Disbursement > Approvals > Top-Up Requests` → open it → **Approve & Add Units**. Back on `/my/wallet`, confirm it shows **Added** and the balance went up. (Try the same payment reference again: it's refused.)
11. As the requester, go to `/my/disbursements` → single send → product `AIRTIME_SAFARICOM_KE`/`AIRTIME_AIRTEL_KE`/`AIRTIME_TELKOM_KE`, MSISDN `254700000001`, amount 5–10000 KES → submit.
12. Confirm: batch status = **Pending Approval**.

## 4. Maker-checker
13. Still as the requester, open the batch: there are no approve buttons, and `/my/approvals` isn't in the menu (they're not an approver).
14. Log in as the approver → **Approvals** tab (`/my/approvals`) → **Review** → **Approve & Send**. The batch moves to **Sending**. (Or reject it with a reason: the requester gets an email and nothing is sent.)
15. Run the dispatch cron (Shell tab):
    ```
    >>> env["oa.disbursement.dispatcher"]._cron_dispatch_due_lines()
    >>> env.cr.commit()
    ```
16. Confirm: line = **Failed**, `error_code = no_credential` (expected — no telco credential configured), wallet reserved balance back to 0.

## 5. Spot checks
17. `Airtime Disbursement > Reporting` → open all 5 views (Disbursements, Batches, Ledger, Top-Ups, Reconciliation Exposure) → confirm each renders.
18. `Settings > Technical > Email > Emails` (or shell `mutt`) → open the new-member and batch-completed emails → confirm real values show, not `{{ ... }}` text.
19. (Optional — needs an `org_admin` member, see note below) Log in as an org_admin → go to `/my/team` → invite a teammate (email, role `agent`/`finance`) → confirm they appear in the Members list and get their own activation email.

---

Done = all steps pass. If something fails, check the corresponding model/file in `README.md`'s bug list before assuming it's new.

**Note on step 19:** you can't invite someone straight into `org_admin` — new members must have 2FA enabled first (a deliberate constraint), which a brand-new invite never has yet. To get an `org_admin` for testing: invite as `agent` (step 8), log in as them, enable 2FA (`My Profile > Account Security`), then have the backend admin change their role to Org Admin in the organization's Members tab.
