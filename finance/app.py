"""Streamlit dashboard:  streamlit run app.py

Reads open short-lived read-only connections so a cron `sync.py` can still take the
write lock; edits open a write connection only for the moment they are saved.
"""

from __future__ import annotations

from datetime import date, timedelta

import altair as alt
import pandas as pd
import streamlit as st

import analytics
import db
from categorizer import NON_SPEND_CATEGORY, SPEND_TYPES
from config import db_path, load_rules

st.set_page_config(page_title="Spending Audit", page_icon="💸", layout="wide")

RULES = load_rules()
CATEGORIES = list(RULES.categories) + list(NON_SPEND_CATEGORY.values())
KINDS = ["expense", "refund", "payment", "transfer", "income"]
SPEND_TYPE_COLORS = alt.Scale(
    domain=["Fixed", "Elastic", "One-Off", "Unclassified"],
    range=["#4C78A8", "#F58518", "#54A24B", "#BAB0AC"],
)


def money(v: float) -> str:
    return f"${v:,.0f}" if abs(v) >= 1000 else f"${v:,.2f}"


@st.cache_data(ttl=60, show_spinner=False)
def query(name: str, *args):
    """Run a named analytics function (or raw SQL) on a fresh read-only connection."""
    with db.session(read_only=True) as con:
        if name == "sql":
            sql, params = args
            return con.execute(sql, list(params)).df()
        return getattr(analytics, name)(con, *args)


def refresh() -> None:
    query.clear()
    st.rerun()


if not db_path().exists():
    st.title("Spending Audit")
    st.info(f"No database at `{db_path()}` yet. Run `python sync.py` (or `python import_csv.py`) first.")
    st.stop()

lo, hi, n_txn = query("data_range")
if not n_txn:
    st.info("The database is empty. Run `python sync.py` or `python import_csv.py` first.")
    st.stop()

as_of = date.today()
st.title("Spending Audit")
st.caption(f"{n_txn:,} transactions · {lo} → {hi} · spend = purchases net of refunds; card payments, "
           "transfers and income are excluded")

tab_overview, tab_txns, tab_leaks = st.tabs(["Overview", "Transactions", "Subscriptions & Leaks"])

# --------------------------------------------------------------------------- overview
with tab_overview:
    burn = query("monthly_burn", 90, as_of)
    subs = query("recurring_table", True)
    per_type = dict(zip(burn.spend_type, burn.per_month))
    c = st.columns(5)
    c[0].metric("Monthly burn (90d)", money(burn.per_month.sum()))
    c[1].metric("Fixed / mo", money(per_type.get("Fixed", 0)))
    c[2].metric("Elastic / mo", money(per_type.get("Elastic", 0)))
    c[3].metric("One-Off / mo", money(per_type.get("One-Off", 0)))
    c[4].metric("Recurring / yr", money(subs.annualized_cost.sum() if not subs.empty else 0),
                help=f"{len(subs)} active recurring charges")

    trend = query("monthly_trend", 12, as_of)
    st.subheader("Monthly spend")
    if trend.empty:
        st.write("No spending in the last 12 months.")
    else:
        st.altair_chart(
            alt.Chart(trend).mark_bar().encode(
                x=alt.X("yearmonth(month):O", title=None),
                y=alt.Y("sum(spend):Q", title="Spend ($)", axis=alt.Axis(format="$,.0f")),
                color=alt.Color("spend_type:N", scale=SPEND_TYPE_COLORS, title="Spend type"),
                order=alt.Order("spend_type:N"),
                tooltip=[alt.Tooltip("yearmonth(month):O", title="Month"), "spend_type:N",
                         alt.Tooltip("spend:Q", format="$,.2f")],
            ).properties(height=320),
            width="stretch",
        )

    left, right = st.columns([3, 2])
    with left:
        st.subheader("Category breakdown")
        rng = st.date_input("Period", (max(lo, as_of - timedelta(days=90)), hi), key="cat_range")
        if isinstance(rng, tuple) and len(rng) == 2:
            cats = query("category_breakdown", rng[0], rng[1])
            if not cats.empty:
                st.altair_chart(
                    alt.Chart(cats[cats.spend > 0]).mark_bar(color="#4C78A8").encode(
                        x=alt.X("spend:Q", title="Spend ($)", axis=alt.Axis(format="$,.0f")),
                        y=alt.Y("category:N", sort="-x", title=None),
                        tooltip=["category", "charges", alt.Tooltip("spend:Q", format="$,.2f")],
                    ).properties(height=max(200, 26 * len(cats))).configure_axisY(labelOverlap=False, labelLimit=180),
                    width="stretch",
                )
    with right:
        st.subheader("Top merchants")
        window = st.radio("Window", ["90 days", "12 months"], horizontal=True, label_visibility="collapsed")
        top = query("top_merchants", 90 if window == "90 days" else 365, 15, as_of)
        st.dataframe(top, hide_index=True, width="stretch",
                     column_config={"merchant": "Merchant", "category": "Category", "charges": "Charges",
                                    "spend": st.column_config.NumberColumn("Spend", format="$%.2f")})

# --------------------------------------------------------------------------- transactions
with tab_txns:
    accounts = query("sql", "SELECT DISTINCT account_name FROM transactions ORDER BY 1", ()).account_name.tolist()
    f1, f2, f3, f4 = st.columns([2, 2, 2, 2])
    date_rng = f1.date_input("Dates", (max(lo, as_of - timedelta(days=90)), hi), key="txn_range")
    sel_accounts = f2.multiselect("Accounts", accounts)
    sel_cats = f3.multiselect("Categories", CATEGORIES + ["Uncategorized"])
    sel_kinds = f4.multiselect("Kinds", KINDS, default=["expense", "refund"])
    g1, g2, g3 = st.columns([4, 1, 1])
    search = g1.text_input("Search description / merchant", "")
    only_recurring = g2.checkbox("Recurring only")
    apply_merchant = g3.checkbox("Apply edits to merchant", help="Also re-tag every past and future "
                                 "transaction from the same merchant (stored in merchant_cache).")

    where, params = ["1=1"], []
    if isinstance(date_rng, tuple) and len(date_rng) == 2:
        where.append("posted_date BETWEEN ? AND ?")
        params += [date_rng[0], date_rng[1]]
    if sel_accounts:
        where.append(f"account_name IN ({', '.join('?' * len(sel_accounts))})")
        params += sel_accounts
    if sel_cats:
        where.append(f"coalesce(category, 'Uncategorized') IN ({', '.join('?' * len(sel_cats))})")
        params += sel_cats
    if sel_kinds:
        where.append(f"kind IN ({', '.join('?' * len(sel_kinds))})")
        params += sel_kinds
    if search:
        where.append("(description ILIKE ? OR merchant_clean ILIKE ?)")
        params += [f"%{search}%"] * 2
    if only_recurring:
        where.append("is_recurring")
    txns = query(
        "sql",
        f"""SELECT transaction_id, posted_date, account_name, merchant_clean AS merchant, description,
                   CAST(amount AS DOUBLE) AS amount, category, spend_type, kind, is_recurring,
                   category_source AS tagged_by
            FROM transactions WHERE {' AND '.join(where)}
            ORDER BY posted_date DESC, transaction_id LIMIT 5000""",
        tuple(params),
    )
    st.caption(f"{len(txns):,} rows · net {money(txns.loc[txns.kind.isin(['expense', 'refund']), 'amount'].sum())}"
               + (" (showing first 5,000)" if len(txns) == 5000 else ""))
    edited = st.data_editor(
        txns.set_index("transaction_id"),
        width="stretch",
        height=520,
        disabled=["posted_date", "account_name", "merchant", "description", "amount", "is_recurring", "tagged_by"],
        column_config={
            "posted_date": st.column_config.DateColumn("Date"),
            "account_name": "Account", "merchant": "Merchant", "description": "Description",
            "tagged_by": st.column_config.TextColumn("Tagged by", help="rule | cache | llm | manual"),
            "amount": st.column_config.NumberColumn("Amount", format="$%.2f", help="+ = money out"),
            "category": st.column_config.SelectboxColumn("Category", options=CATEGORIES),
            "spend_type": st.column_config.SelectboxColumn("Spend type", options=list(SPEND_TYPES)),
            "kind": st.column_config.SelectboxColumn("Kind", options=KINDS),
            "is_recurring": st.column_config.CheckboxColumn("Recurring"),
        },
        key="txn_editor",
    )
    cols = ["category", "spend_type", "kind"]
    original = txns.set_index("transaction_id")[cols]
    after = edited[cols]
    changed = (after.ne(original) & ~(after.isna() & original.isna())).any(axis=1)
    if changed.any():
        st.warning(f"{int(changed.sum())} unsaved edit(s).")
        if st.button("Save category overrides", type="primary"):
            with db.session() as con:
                touched = 0
                for tid, row in edited[changed].iterrows():
                    cat = row.category or "Other"
                    spend_type = row.spend_type or RULES.category_spend_type.get(cat, "Elastic")
                    touched += db.set_manual_category(con, tid, cat, spend_type, row.kind, apply_merchant)
                analytics.refresh_recurring(con)
            st.success(f"Saved. {touched} transaction(s) updated.")
            refresh()

# --------------------------------------------------------------------------- leaks
with tab_leaks:
    show_lapsed = st.toggle("Include lapsed / cancelled", value=False)
    rec = query("recurring_table", not show_lapsed)
    hikes = query("price_increases")
    active = rec[rec.is_active] if not rec.empty else rec
    m = st.columns(4)
    m[0].metric("Active recurring", len(active))
    m[1].metric("Per year", money(active.annualized_cost.sum() if not active.empty else 0))
    m[2].metric("Per month", money(active.annualized_cost.sum() / 12 if not active.empty else 0))
    m[3].metric("Price increases", len(hikes))

    st.subheader("Recurring charges")
    st.dataframe(
        rec[["merchant_clean", "category", "cadence", "last_amount", "annualized_cost", "charge_count",
             "first_date", "last_date", "next_expected", "price_change_pct", "is_active"]] if not rec.empty else rec,
        hide_index=True, width="stretch",
        column_config={
            "merchant_clean": "Merchant", "category": "Category", "cadence": "Cadence",
            "first_date": "First", "last_date": "Last", "next_expected": "Next expected",
            "last_amount": st.column_config.NumberColumn("Amount", format="$%.2f"),
            "annualized_cost": st.column_config.NumberColumn("Per year", format="$%.2f"),
            "price_change_pct": st.column_config.NumberColumn("Δ vs prev", format="%+.1f%%"),
            "charge_count": "Charges",
            "is_active": "Active",
        },
    )

    if not active.empty:
        upcoming = active[pd.to_datetime(active.next_expected) <= pd.Timestamp(as_of + timedelta(days=30))]
        st.subheader(f"Due in the next 30 days · {money(upcoming.last_amount.sum())}")
        st.dataframe(upcoming[["next_expected", "merchant_clean", "last_amount"]].sort_values("next_expected"),
                     hide_index=True, column_config={"last_amount": st.column_config.NumberColumn("Amount", format="$%.2f"),
                                                     "merchant_clean": "Merchant", "next_expected": "Expected"})

    st.subheader("Price increases")
    if hikes.empty:
        st.write("No price increases detected on active recurring charges.")
    else:
        st.dataframe(hikes, hide_index=True, width="stretch", column_config={
            "merchant_clean": "Merchant",
            "first_amount": st.column_config.NumberColumn("First seen", format="$%.2f"),
            "prev_amount": st.column_config.NumberColumn("Prev", format="$%.2f"),
            "last_amount": st.column_config.NumberColumn("Now", format="$%.2f"),
            "price_change_pct": st.column_config.NumberColumn("vs prev", format="%+.1f%%"),
            "change_since_first_pct": st.column_config.NumberColumn("vs first", format="%+.1f%%"),
            "annualized_cost": st.column_config.NumberColumn("Per year", format="$%.2f"),
        })

    st.subheader("Convenience creep · last 90 days vs prior 90")
    creep = query("convenience_creep", None, 90, as_of)
    st.dataframe(creep, hide_index=True, width="stretch", column_config={
        "bucket": "Bucket", "charges": "Charges", "per_week": st.column_config.NumberColumn("/ week", format="%.1f"),
        "avg_ticket": st.column_config.NumberColumn("Avg ticket", format="$%.2f"),
        "spend": st.column_config.NumberColumn("90d spend", format="$%.2f"),
        "per_month": st.column_config.NumberColumn("/ month", format="$%.2f"),
        "prev_spend": st.column_config.NumberColumn("Prior 90d", format="$%.2f"),
        "change_pct": st.column_config.NumberColumn("Change", format="%+.1f%%"),
        "annualized": st.column_config.NumberColumn("Annualized", format="$%.2f"),
    })
    bucket_map = [(b, c) for b, cats in RULES.convenience_buckets.items() for c in cats]
    if bucket_map:
        values = ", ".join("(?, ?)" for _ in bucket_map)
        monthly = query("sql", f"""
            WITH m(bucket, category) AS (VALUES {values})
            SELECT CAST(date_trunc('month', t.posted_date) AS DATE) AS month, m.bucket,
                   round(sum(CAST(t.amount AS DOUBLE)), 2) AS spend, count(*) AS charges
            FROM transactions t JOIN m ON t.category = m.category
            WHERE t.kind IN ('expense', 'refund') AND t.posted_date >= ?::DATE - INTERVAL 12 MONTH
            GROUP BY ALL ORDER BY month""", tuple(x for pair in bucket_map for x in pair) + (as_of,))
        if not monthly.empty:
            st.altair_chart(
                alt.Chart(monthly).mark_line(point=True).encode(
                    x=alt.X("yearmonth(month):O", title=None),
                    y=alt.Y("spend:Q", title="Spend ($)", axis=alt.Axis(format="$,.0f")),
                    color=alt.Color("bucket:N", title="Bucket"),
                    tooltip=["bucket", alt.Tooltip("yearmonth(month):O", title="Month"),
                             alt.Tooltip("spend:Q", format="$,.2f"), "charges"],
                ).properties(height=300),
                width="stretch",
            )

    if st.button("Re-run recurring detection"):
        with db.session() as con:
            analytics.refresh_recurring(con)
        refresh()
