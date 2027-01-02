import json

from strategy_audit import every_rating as er


def row(name, config, balance, *, strategy="known_methods", trades=200, new=30, before=100.0, after=50.0, t=2.5, ruined=None, fall=20.0, burnt=0, tf="1h"):
    return {"strategy": strategy, "name": name, "config": config, "timeframe": tf, "trades": trades, "net_bps": 1.0,
            "account": {"balance": balance, "trades": trades, "trades_2026": new, "before_2026": before, "in_2026": after, "t": 9.0, "t_week": t, "ruined": ruined, "drawdown_pct": fall, "liquidations": burnt}}


def test_leaders_hold_one_setting_per_name_and_tell_about_its_neighbours():
    x = er.rating([row("A", "1", 3000.0), row("A", "2", 2000.0), row("A", "3", 500.0), row("B", "1", 2500.0), row("C", "1", 9000.0, trades=99)])
    assert [(r["name"], r["config"]) for r in x["leaders"]] == [("A", "1"), ("B", "1")]
    assert x["leaders"][0]["settings"] == 3 and x["leaders"][0]["settings_in_profit"] == 2 and x["leaders"][0]["median_balance"] == 2000.0


def test_steady_needs_every_condition():
    good = row("G", "1", 1500.0)
    bad = [row("B1", "1", 1500.0, after=-1.0), row("B2", "1", 1500.0, before=-1.0), row("B3", "1", 1500.0, t=1.9), row("B4", "1", 1500.0, fall=51.0), row("B5", "1", 1500.0, new=19),
           row("B6", "1", 1500.0, ruined="2024-01-01"), row("B7", "1", 1500.0), row("B7", "2", 900.0, t=0.0), row("B7", "3", 900.0, t=0.0)]
    x = er.rating([good, *bad])
    assert [r["name"] for r in x["steady"]] == ["G"] and x["steady_settings"] == 1


def test_journal_copies_count_only_where_there_is_nothing_else():
    x = er.rating([row("A", "1", 1100.0), row("A_BASE (journal)", "journal", 1100.0), row("A_WF (journal)", "journal", 800.0), row("L_BASE (journal)", "journal", 1200.0, strategy="legacy_grid")])
    assert x["total"]["settings"] == 2 and {r["strategy"] for r in x["families"]} == {"known_methods", "legacy_grid"}
    assert x["walked"]["settings"] == 1 and x["walked"]["leaders"][0]["balance"] == 800.0


def test_the_choice_on_the_past_sees_only_the_past():
    x = er.rating([row("A", "1", 0.0, before=10.0, after=-5.0), row("A", "2", 0.0, before=5.0, after=99.0), row("B", "1", 0.0, before=-1.0, after=7.0)])["choice"]
    assert x["chosen"] == {"accounts": 2, "in_profit_2026": 1, "median_2026": 1.0, "mean_2026": 1.0}
    assert x["chosen_with_profit_before"]["accounts"] == 1 and x["chosen_with_profit_before"]["median_2026"] == -5.0


def test_future_activity_neither_qualifies_nor_disqualifies_a_setting():
    x = er.rating([row("A", "1", 0.0, new=0, before=10.0, after=0.0),
                   row("A", "2", 0.0, before=5.0, after=99.0),
                   row("B", "1", 0.0, trades=120, new=40, before=100.0, after=500.0)])["choice"]
    assert x["chosen"] == {"accounts": 1, "in_profit_2026": 0, "median_2026": 0.0, "mean_2026": 0.0}
    assert x["all"]["accounts"] == 2 and x["rank_correlation"] is None


def test_totals_add_up_and_the_record_is_plain_json():
    x = er.rating([row("A", "1", 3000.0, burnt=2), row("B", "1", 10.0, ruined="2023-05-01", burnt=10, tf="5m"), row("CH_1H_COIN", "1", 900.0, strategy="chaos_trading")])
    assert (x["total"]["liquidations"], x["total"]["ruined"], x["total"]["in_profit"]) == (12, 1, 1)
    assert [r["name"] for r in x["most_liquidated"]] == ["B", "A"] and x["luck"]["coin"]["settings"] == 1
    json.dumps(x)
