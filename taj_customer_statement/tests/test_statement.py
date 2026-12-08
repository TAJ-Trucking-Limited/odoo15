from datetime import date

from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged
from odoo.tests.common import new_test_user


@tagged("post_install", "-at_install")
class TestCustomerStatement(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tzs = cls.env.ref("base.TZS")
        cls.usd = cls.env.ref("base.USD")
        cls.tzs.active = True
        cls.usd.active = True
        cls.company = cls.env["res.company"].create({
            "name": "TAJ statement fixture",
            "currency_id": cls.tzs.id,
        })
        cls.env = cls.env(context={**cls.env.context, "allowed_company_ids": [cls.company.id]})
        cls.receivable, cls.offset = cls.env["account.account"].create([
            {
                "name": "Fixture receivable", "code": "121000", "reconcile": True,
                "account_type": "asset_receivable", "company_ids": [Command.set(cls.company.ids)],
            },
            {
                "name": "Fixture offset", "code": "400000",
                "account_type": "income", "company_ids": [Command.set(cls.company.ids)],
            },
        ])
        cls.journal = cls.env["account.journal"].create({
            "name": "Fixture journal", "code": "FIX", "type": "general",
            "company_id": cls.company.id,
        })
        cls.customer = cls.env["res.partner"].create({
            "name": "Fixture customer", "is_company": True,
        })
        cls.service = cls.env["taj.customer.statement.service"]

    def _post(self, day, currency, amounts, partner=None):
        """Post the captured receivable components and an offset in a local fixture."""
        partner = partner or self.customer
        line_vals = [
            Command.create({
                "name": "Fixture installment", "account_id": self.receivable.id,
                "partner_id": partner.id, "currency_id": currency.id,
                "balance": balance, "amount_currency": native, "date_maturity": maturity,
            })
            for balance, native, maturity in amounts
        ]
        line_vals.append(Command.create({
            "name": "Fixture offset", "account_id": self.offset.id, "currency_id": currency.id,
            "balance": -sum(row[0] for row in amounts),
            "amount_currency": -sum(row[1] for row in amounts),
        }))
        move = self.env["account.move"].create({
            "journal_id": self.journal.id, "date": day, "line_ids": line_vals,
        })
        move.action_post()
        return move.line_ids.filtered(lambda line: line.account_id == self.receivable)

    def _partial(self, debit, credit, book_amount, debit_native, credit_native, fx=None):
        return self.env["account.partial.reconcile"].create({
            "debit_move_id": debit.id, "credit_move_id": credit.id, "amount": book_amount,
            "debit_amount_currency": debit_native, "credit_amount_currency": credit_native,
            "exchange_move_id": fx.move_id.id if fx else False,
        })

    def _april_fixture(self):
        # Reproduce the posted items and exact partials in the captured native ledger rerun.
        first, second = self._post(date(2025, 9, 2), self.usd, [
            (1_875_000, 750, date(2025, 10, 2)),
            (625_000, 250, date(2026, 5, 17)),
        ])
        for day, paid, allocated, dollars in (
            (17, 1_300_000, 1_250_000, 500),
            (20, 650_000, 625_000, 250),
        ):
            receipt_date = date(2026, 4, day)
            receipt = self._post(receipt_date, self.tzs, [(-paid, -paid, receipt_date)])
            gain = paid - allocated
            fx = self._post(date(2026, 4, 30), self.tzs, [(gain, gain, False)])
            self._partial(first, receipt, allocated, dollars, allocated, fx)
            self._partial(fx, receipt, gain, gain, gain)
        return second

    def _generate(self, end=date(2026, 4, 30), customer=None):
        return self.service.generate(
            self.company.id, (customer or self.customer).id, "2026-04-01", end,
        )

    @staticmethod
    def _positions(statement):
        return {position["currency"]: position for position in statement["currency_positions"]}

    def test_april_matches_captured_native_controls(self):
        self._april_fixture()
        statement = self._generate()
        self.assertEqual(statement["book_control"], {
            "currency": "TZS", "opening": 2_500_000, "debits": 75_000,
            "credits": 1_950_000, "closing": 625_000,
        })
        positions = self._positions(statement)
        self.assertEqual(positions["USD"]["opening"], 1000)
        self.assertEqual(positions["USD"]["outstanding"], 250)
        self.assertEqual(positions["USD"]["gross_overdue"], 0)
        self.assertEqual(positions["TZS"]["gross_overdue"], 0)
        self.assertEqual(positions["TZS"]["closing"], 0)
        self.assertEqual(len(statement["transactions"]), 4)
        allocations = [leg for row in statement["transactions"] for leg in row["allocations"]]
        self.assertTrue(any(
            leg["debit_amount"] == 500 and leg["credit_amount"] == 1_250_000
            for leg in allocations
        ))

    def test_post_cutoff_entry_and_allocation_excluded(self):
        child = self.env["res.partner"].create({
            "name": "Fixture billing contact", "parent_id": self.customer.id,
        })
        opening = self._post(date(2026, 3, 31), self.tzs, [(100, 100, False)], child)
        future = self._post(date(2026, 5, 1), self.tzs, [(-100, -100, False)])
        self._partial(opening, future, 100, 100, 100)
        statement = self._generate(customer=child)
        self.assertEqual(statement["transactions"], [])
        self.assertEqual(statement["book_control"]["opening"], 100)
        self.assertEqual(statement["book_control"]["closing"], 100)
        self.assertEqual(self._positions(statement)["TZS"]["outstanding"], 100)

    def test_due_today_keeps_outstanding_and_is_not_overdue(self):
        self._april_fixture()
        today = self._positions(self._generate(date(2026, 5, 17)))["USD"]
        tomorrow = self._positions(self._generate(date(2026, 5, 18)))["USD"]
        self.assertEqual((today["outstanding"], today["due_today"], today["gross_overdue"]), (250, 250, 0))
        self.assertEqual((tomorrow["due_today"], tomorrow["gross_overdue"]), (0, 250))

    def test_genuine_credit_and_fx_clearing_have_separate_positions(self):
        self._april_fixture()
        self._post(date(2026, 4, 17), self.tzs, [(-260_000, -260_000, False)])
        self._post(date(2026, 4, 17), self.usd, [(-260_000, -100, False)])
        position = self._positions(self._generate(date(2026, 4, 18)))
        self.assertEqual(position["TZS"]["genuine_unapplied_credit"], 260_000)
        self.assertEqual(position["TZS"]["pending_fx_clearing"], 50_000)
        self.assertEqual(position["USD"]["genuine_unapplied_credit"], 100)
        self.assertEqual(position["USD"]["outstanding"], 500)

    def test_readonly_accountant_needs_the_customer_statement_group(self):
        readonly = new_test_user(
            self.env, login="taj-readonly-accountant", groups="account.group_account_readonly",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        with self.assertRaisesRegex(AccessError, "Customer Statement access"):
            self.service.with_user(readonly).generate(
                self.company.id, self.customer.id, "2026-04-01", "2026-04-30",
            )
        statement_user = new_test_user(
            self.env, login="taj-statement-user", groups="taj_customer_statement.group_customer_statement",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        self.assertTrue(self.service.with_user(statement_user).generate(
            self.company.id, self.customer.id, "2026-04-01", "2026-04-30",
        )["can_issue"])
        manager = new_test_user(
            self.env, login="taj-account-manager", groups="account.group_account_manager",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        self.assertTrue(self.service.with_user(manager).generate(
            self.company.id, self.customer.id, "2026-04-01", "2026-04-30",
        )["can_issue"])

    def test_in_period_invoice_with_two_installments_is_one_row_with_one_total(self):
        invoice = self._post(date(2026, 4, 10), self.usd, [
            (1_250_000, 500, date(2026, 4, 20)),
            (1_250_000, 500, date(2026, 5, 20)),
        ])
        statement = self._generate()
        self.assertEqual(len(invoice), 2)
        self.assertEqual([row["move_id"] for row in statement["transactions"]], invoice.move_id.ids)
        row = statement["transactions"][0]
        self.assertEqual(sorted(item["maturity"] for item in row["items"]), ["2026-04-20", "2026-05-20"])
        usd = self._positions(statement)["USD"]
        self.assertEqual(usd["debits"], 1000)
        self.assertEqual(usd["outstanding"], 1000)
        self.assertEqual(usd["gross_overdue"], 500)
        self.assertEqual(usd["due_today"], 0)
        self.assertEqual(statement["book_control"]["debits"], 2_500_000)
        self.assertEqual(row["running_positions"], [{"currency_id": self.usd.id, "currency": "USD", "amount": 1000}])

    def test_unauthorized_company_and_user_are_rejected(self):
        other_company = self.env.ref("base.main_company")
        outsider = new_test_user(
            self.env, login="taj-outside-accounting",
            groups="account.group_account_readonly,taj_customer_statement.group_customer_statement",
            context={"no_reset_password": True},
            company_id=other_company.id, company_ids=[Command.set(other_company.ids)],
        )
        with self.assertRaises(AccessError):
            self.service.with_user(outsider).with_context(allowed_company_ids=other_company.ids).generate(
                self.company.id, self.customer.id, "2026-04-01", "2026-04-30",
            )
        unprivileged = new_test_user(
            self.env, login="taj-non-accounting", groups="base.group_user",
            context={"no_reset_password": True},
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)],
        )
        with self.assertRaises(AccessError):
            self.service.with_user(unprivileged).generate(
                self.company.id, self.customer.id, "2026-04-01", "2026-04-30",
            )

        accountant = new_test_user(
            self.env, login="taj-accounting",
            groups="account.group_account_readonly,taj_customer_statement.group_customer_statement",
            context={"no_reset_password": True},
            company_id=self.company.id, company_ids=[Command.set(self.company.ids)],
        )
        other_customer = self.env["res.partner"].create({"name": "Different customer"})
        invoice = self._post(date(2026, 4, 10), self.tzs, [(100, 100, False)])
        other_credit = self._post(date(2026, 4, 11), self.tzs, [(-100, -100, False)], other_customer)
        self._partial(invoice, other_credit, 100, 100, 100)
        statement = self.service.with_user(accountant).generate(
            self.company.id, self.customer.id, "2026-04-01", "2026-04-30",
        )
        self.assertFalse(statement["can_issue"])
        self.assertEqual(statement["warnings"], [
            {"code": "cross_scope_allocation", "date": "2026-04-11"},
        ])
        self.assertEqual([row["move_id"] for row in statement["transactions"]], invoice.move_id.ids)
        self.assertEqual(statement["transactions"][0]["allocations"], [])
