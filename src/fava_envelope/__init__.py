# from beancount.core.number import Decimal
# from fava import __version__ as fava_version
# from fava.context import g
from __future__ import annotations

import calendar
import datetime
import re
from collections import defaultdict, namedtuple
from dataclasses import dataclass
from decimal import Decimal

import pandas as pd
from beancount.core import account_types, amount, convert, data, inventory
from beancount.parser import options
from beanquery import query
from fava.core.query import DecimalColumn, QueryResultTable, StrColumn
from fava.ext import FavaExtensionBase
from fava.helpers import FavaAPIError

# from .modules.beancount_envelope import BeancountEnvelope

ExtensionConfig = namedtuple("ExtensionConfig", ["budgets"])
BudgetConfig = namedtuple(
    "BudgetConfig",
    [
        "name",
        "start_date",
        "end_date",
        "budget_accounts",
        "mappings",
        "income_accounts",
        "currency",
    ],
)
Account = str
Month = int
Year = int
MonthTuple = tuple[Year, Month]


@dataclass(frozen=True)
class BudgetCtx:
    months: list[str]
    top: pd.DataFrame
    envelopes: pd.DataFrame


def _add_months(date: datetime.date, months: int) -> datetime.date:
    month_index = date.month - 1 + months
    year = date.year + month_index // 12
    month = month_index % 12 + 1
    day = min(date.day, calendar.monthrange(year, month)[1])
    return datetime.date(year, month, day)


class EnvelopeBudget(FavaExtensionBase):
    report_title = "Envelope Budget"

    def _default_currency(self) -> str:
        operating_currencies = self.ledger.options.get("operating_currency") or []
        return operating_currencies[0] if operating_currencies else "USD"

    def read_legacy_config(self) -> BudgetConfig | None:
        """Read the old `custom "envelope"` directive-based configuration."""
        start_date_str = None
        months_ahead = 0
        budget_accounts = []
        mappings = []
        income_accounts = []
        currency = None
        found = False

        for entry in self.ledger.all_entries:
            if not isinstance(entry, data.Custom):
                continue
            if not entry.type.startswith("envelope") or not entry.values:
                continue
            if len(entry.values) < 2:
                continue
            key = entry.values[0].value
            if key == "allocate":
                found = True
            elif key == "start date":
                start_date_str = entry.values[1].value
                found = True
            elif key == "months ahead":
                months_ahead = int(entry.values[1].value)
                found = True
            elif key == "budget account":
                budget_accounts.append(re.compile(entry.values[1].value))
                found = True
            elif key == "mapping" and len(entry.values) >= 3:
                mappings.append(
                    (re.compile(entry.values[1].value), entry.values[2].value)
                )
                found = True
            elif key == "income account":
                income_accounts.append(re.compile(entry.values[1].value))
                found = True
            elif key == "currency":
                currency = entry.values[1].value
                found = True

        if not found:
            return None

        start_date = datetime.datetime.strptime(
            start_date_str or "2000-01", "%Y-%m"
        ).date()
        end_date = _add_months(datetime.date.today(), months_ahead)
        if not budget_accounts:
            budget_accounts = [re.compile("Assets:*")]
        currency = currency or self._default_currency()

        return BudgetConfig(
            name=f"Envelope Budget {currency}",
            start_date=start_date,
            end_date=end_date,
            budget_accounts=budget_accounts,
            mappings=mappings,
            income_accounts=income_accounts,
            currency=currency,
        )

    # config is only loaded on fava start and will not be reloaed on file change
    def read_extension_config(self) -> ExtensionConfig:
        cfg = self.config if isinstance(self.config, dict) else {}

        procesed_config: ExtensionConfig = ExtensionConfig(budgets=[])

        budgets = cfg.get("budgets", [])
        if not budgets:
            legacy_budget = self.read_legacy_config()
            if legacy_budget is not None:
                procesed_config.budgets.append(legacy_budget)
            return procesed_config

        for b in budgets:
            start_date_str = b.get("start date", "2000-01")  # TODO
            start_date = datetime.datetime.strptime(
                start_date_str, "%Y-%m"
            ).date()

            today = datetime.date.today()
            months_ahead = int(b.get("months ahead", 0))
            end_date = _add_months(today, months_ahead)

            processed_budget_accounts = []
            for ba in b.get("budget accounts", ["Assets:*"]):
                processed_budget_accounts.append(re.compile(ba))

            processed_mappings = []
            for m in b.get("mappings", b.get("mapping", [])):
                map_set = (re.compile(m.get("from")), m.get("to"))
                processed_mappings.append(map_set)

            income_accounts = b.get("inc account", [])
            if isinstance(income_accounts, str):
                income_accounts = (
                    [re.compile(income_accounts)] if income_accounts else []
                )
            else:
                income_accounts = [re.compile(ia) for ia in income_accounts]

            processed_budget = BudgetConfig(
                name=b.get("name", ""),
                start_date=start_date,
                end_date=end_date,
                budget_accounts=processed_budget_accounts,
                mappings=processed_mappings,
                income_accounts=income_accounts,
                currency=b.get("currency", self._default_currency()),
            )
            procesed_config.budgets.append(processed_budget)

        return procesed_config

    def after_load_file(self) -> None:
        self.extension_config = self.read_extension_config()

        self.budgets = []

        for budget in self.extension_config.budgets:
            bc = self.process_budget(budget)
            self.budgets.append(bc)
        # print(self.budgets[0].top)
        # print(self.budgets[0].envelopes)

    def process_budget(self, cfg: BudgetConfig) -> BudgetCtx:
        months = []
        cur = cfg.start_date
        end = cfg.end_date
        while cur < end:
            months.append(f"{cur.year}-{str(cur.month).zfill(2)}")
            month = cur.month - 1 + 1
            year = cur.year + month // 12
            month = month % 12 + 1
            cur = datetime.date(year, month, 1)

        activity = self.calc_budget_accconut_activity(cfg)
        envelope_df = self.build_envelope_df(months, activity, cfg)
        top_df = self.build_top_df(cfg, months, activity)

        # Set available
        for index in envelope_df.index:
            for index2, month in enumerate(months):
                if index2 == 0:
                    envelope_df.loc[index, (month, "available")] = (
                        envelope_df.loc[index, (month, "budgeted")]
                        + envelope_df.loc[index, (month, "activity")]
                    )
                else:
                    prev_available = envelope_df.loc[
                        index, (months[index2 - 1], "available")
                    ]
                    if prev_available > 0:
                        envelope_df.loc[index, (month, "available")] = (
                            prev_available
                            + envelope_df.loc[index, (month, "budgeted")]
                            + envelope_df.loc[index, (month, "activity")]
                        )
                    else:
                        envelope_df.loc[index, (month, "available")] = (
                            envelope_df.loc[index, (month, "budgeted")]
                            + envelope_df.loc[index, (month, "activity")]
                        )
        # Set overspent
        for index, month in enumerate(months):
            if index == 0:
                top_df.loc["Overspent", month] = Decimal(0.00)
            else:
                overspent = Decimal(0.00)
                for index2, row in envelope_df.iterrows():
                    if row[months[index - 1], "available"] < Decimal(0.00):
                        overspent += Decimal(
                            row[months[index - 1], "available"]
                        )
                top_df.loc["Overspent", month] = overspent

        # Set Budgeted for month
        for month in months:
            top_df.loc["Budgeted", month] = Decimal(
                -1 * envelope_df[month, "budgeted"].sum()
            )

        # Adjust Avail Income
        for index, month in enumerate(months):
            if index == 0:
                continue
            else:
                prev_month = months[index - 1]
                top_df.loc["Avail Income", month] = (
                    top_df.loc["Avail Income", month]
                    + top_df.loc["Avail Income", prev_month]
                    + top_df.loc["Overspent", prev_month]
                    + top_df.loc["Budgeted", prev_month]
                )

        # Set Budgeted in the future
        for index, month in enumerate(months):
            sum_total = top_df[month].sum()
            if (index == len(months) - 1) or sum_total < 0:
                top_df.loc["Budgeted Future", month] = Decimal(0.00)
            else:
                next_month = months[index + 1]
                opp_budgeted_next_month = (
                    top_df.loc["Budgeted", next_month] * -1
                )
                if opp_budgeted_next_month < sum_total:
                    top_df.loc["Budgeted Future", month] = Decimal(
                        -1 * opp_budgeted_next_month
                    )
                else:
                    top_df.loc["Budgeted Future", month] = Decimal(
                        -1 * sum_total
                    )

        # Set to be budgeted
        for index, month in enumerate(months):
            top_df.loc["To Be Budgeted", month] = Decimal(top_df[month].sum())

        return BudgetCtx(months=months, top=top_df, envelopes=envelope_df)

    def bootstrap(self, id: int, month: Month):
        if not 0 <= id < len(self.budgets):
            raise FavaAPIError(
                f"invalid dashboard ID: {id}, maybe no budgets defined"
            )
        return {
            "budgets": self.extension_config.budgets,
            "months": self.budgets[id].months,
            "top": self.generate_income_query_table(
                self.budgets[id].top, month
            ),
            "envelopes": self.generate_envelope_query_table(
                self.budgets[id].envelopes, month
            ),
        }

    def build_top_df(self, cfg, months, balances) -> pd.DataFrame:
        df = pd.DataFrame(columns=months)

        # Calculate Starting Balance Income
        starting_balance = Decimal(0.0)
        query_str = (
            f"select account, convert(sum(position),'{cfg.currency}')"
            + f" from close on {months[0]}-01 group by 1 order by 1;"
        )
        rows = query.run_query(
            self.ledger.all_entries,
            self.ledger.options,
            query_str,
            numberify=True,
        )
        for row in rows[1]:
            if any(regexp.match(row[0]) for regexp in cfg.budget_accounts):
                if row[1] is not None:
                    starting_balance += row[1]

        df = df.fillna(Decimal(0.00))
        df.loc["Avail Income", :] = Decimal(0.00)

        for account in balances.keys():
            if account != "Income":
                continue
            for month in balances[account]:
                month_str = f"{str(month[0])}-{str(month[1]).zfill(2)}"
                total = balances[account].get(month) * -1
                df.loc["Avail Income", month_str] = Decimal(total)

        df.loc["Avail Income", months[0]] = (
            df.loc["Avail Income", months[0]] + starting_balance
        )

        return df

    def build_envelope_df(
        self, months, balances, cfg: BudgetConfig | None = None
    ) -> pd.DataFrame:
        column_index = pd.MultiIndex.from_product(
            [months, ["budgeted", "activity", "available"]],
            names=["Month", "col"],
        )
        df = pd.DataFrame(columns=column_index)
        df.index.name = "Envelopes"

        for account in balances.keys():
            if account == "Income":
                continue
            for month in balances[account]:
                month_str = f"{str(month[0])}-{str(month[1]).zfill(2)}"
                total = balances[account].get(month) * -1
                df.loc[account, (month_str, "activity")] = amount.Decimal(
                    total
                )

        # Apply `custom "envelope" "allocate"` budget allocations
        if cfg is not None:
            valid_months = set(months)
            envelope_types = {"envelope", f"envelope{cfg.currency}"}
            for entry in self.ledger.all_entries:
                if not isinstance(entry, data.Custom):
                    continue
                if entry.type not in envelope_types:
                    continue
                if len(entry.values) < 3:
                    continue
                if entry.values[0].value != "allocate":
                    continue
                account = entry.values[1].value
                allocated = entry.values[2].value
                if hasattr(allocated, "number"):
                    if getattr(allocated, "currency", None) not in (
                        None,
                        cfg.currency,
                    ):
                        continue
                    allocated = allocated.number
                if not isinstance(allocated, Decimal):
                    allocated = Decimal(str(allocated))
                month_str = f"{entry.date.year}-{entry.date.month:02d}"
                if month_str not in valid_months:
                    continue
                if account not in df.index:
                    df.loc[account] = Decimal(0.00)
                current = df.loc[account, (month_str, "budgeted")]
                if pd.isna(current):
                    current = Decimal(0.00)
                df.loc[account, (month_str, "budgeted")] = (
                    Decimal(current) + allocated
                )

        df = df.fillna(Decimal(0.00))

        # Set available
        for index in df.index:
            for index2, month in enumerate(months):
                if index2 == 0:
                    df.loc[index, (month, "available")] = (
                        df.loc[index, (month, "budgeted")]
                        + df.loc[index, (month, "activity")]
                    )
                else:
                    prev_available = df.loc[
                        index, (months[index2 - 1], "available")
                    ]
                    if prev_available > 0:
                        df.loc[index, (month, "available")] = (
                            prev_available
                            + df.loc[index, (month, "budgeted")]
                            + df.loc[index, (month, "activity")]
                        )
                    else:
                        df.loc[index, (month, "available")] = (
                            df.loc[index, (month, "budgeted")]
                            + df.loc[index, (month, "activity")]
                        )
        return df

    def calc_budget_accconut_activity(
        self, cfg
    ) -> dict[Account, dict[MonthTuple, amount.Decimal]]:
        acctypes = options.get_account_types(self.ledger.options)

        balances = defaultdict(lambda: defaultdict(inventory.Inventory))
        for entry in data.filter_txns(self.ledger.all_entries):
            # Check entry in date range
            if entry.date < cfg.start_date or entry.date > cfg.end_date:
                continue
            month = (entry.date.year, entry.date.month)

            contains_budget_accounts = False
            for posting in entry.postings:
                if any(
                    regexp.match(posting.account)
                    for regexp in cfg.budget_accounts
                ):
                    contains_budget_accounts = True
                    break
            if not contains_budget_accounts:
                continue

            for posting in entry.postings:
                account = posting.account
                for regexp, target_account in cfg.mappings:
                    if regexp.match(account):
                        account = target_account
                        break
                account_type = account_types.get_account_type(account)
                if posting.units.currency != cfg.currency:
                    orig = posting.units.number
                    if posting.price is not None:
                        converted = posting.price.number * orig
                        posting = data.Posting(
                            posting.account,
                            amount.Amount(converted, cfg.currency),
                            posting.cost,
                            None,
                            posting.flag,
                            posting.meta,
                        )
                    else:
                        continue

                if account_type == acctypes.income or (
                    any(
                        regexp.match(account) for regexp in cfg.income_accounts
                    )
                ):
                    account = "Income"
                elif any(
                    regexp.match(posting.account)
                    for regexp in cfg.budget_accounts
                ):
                    continue

                balances[account][month].add_position(posting)

        # Reduce the final balances to numbers
        sbalances: dict[Account, dict[MonthTuple, amount.Decimal]] = (
            defaultdict(dict)
        )
        for account, months in sorted(balances.items()):
            for month, balance in sorted(months.items()):
                year, mth = month
                date = datetime.date(year, mth, 1)
                balance = balance.reduce(
                    convert.get_value, self.ledger.prices, date
                )
                balance = balance.reduce(
                    convert.convert_position,
                    cfg.currency,
                    self.ledger.prices,
                    date,
                )
                try:
                    pos = balance.get_only_position()
                except AssertionError:
                    raise
                total = (
                    pos.units.number
                    if pos and pos.units
                    else amount.Decimal(0)
                )
                sbalances[account][month] = total

        return sbalances

    # def get_currencies(self):
    #     if "currencies" in self.config:
    #         return self.config["currencies"]
    #     else:
    #         return None

    # def check_month_in_available_months(self, month, currency):
    #     if month:
    #         if month in self.get_budgets_months_available(currency):
    #             return True
    #     return False

    # def generate_budget_df(self, currency):
    #     self.currency = currency
    #     module = BeancountEnvelope(
    #         g.ledger.all_entries, self.ledger.options, self.currency
    #     )
    #     (
    #         self.income_tables,
    #         self.envelope_tables,
    #         self.currency,
    #     ) = module.envelope_tables()

    def get_budget_months(self, id: int):
        if not 0 <= id < len(self.budgets):
            raise FavaAPIError(
                f"invalid dashboard ID: {id}, maybe no budgets defined"
            )
        return self.budgets[id].months

    def generate_income_query_table(self, df, month) -> QueryResultTable:
        rows = []

        if month is not None:
            rows.extend(
                [
                    ("Funds for month", df.loc["Avail Income", month]),
                    ("Overspent in prev month", df.loc["Overspent", month]),
                    ("Budgeted for month", df.loc["Budgeted", month]),
                    (
                        "To be budgeted for month",
                        df.loc["To Be Budgeted", month],
                    ),
                    (
                        "Budgeted in the future",
                        df.loc["Budgeted Future", month],
                    ),
                ]
            )

        return QueryResultTable(
            [StrColumn("Name"), DecimalColumn("Amount")], rows
        )

    def generate_envelope_query_table(self, df, month) -> QueryResultTable:
        rows = []

        if month is not None:
            for index, e_row in df.iterrows():
                rows.append(
                    (
                        index,
                        e_row[month, "budgeted"],
                        e_row[month, "activity"],
                        e_row[month, "available"],
                    )
                )

        return QueryResultTable(
            [
                StrColumn("Account"),
                DecimalColumn("Budgeted"),
                DecimalColumn("Activity"),
                DecimalColumn("Available"),
            ],
            rows,
        )
