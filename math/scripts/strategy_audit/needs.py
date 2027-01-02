"""The board on which the engine writes what it lacks, for the people who write its code.

    python -m strategy_audit.needs show <directory>
    python -m strategy_audit.needs answer <directory> <key> "<what was decided or done>"

Before each publication every module's state is looked at and turned into wishes (``wishes``). Each has a key that does not
change, so that a wish keeps its age while it is there, closes by itself when its cause is gone, and is not raised again once it
was answered (``SILENT`` days). Kinds: DATA something is missing or old in the market data; IDEA what kind of knowledge is missing;
CODE a part or a topic nobody has written; FIX something fails; WAIT only time helps.

The board gives nothing to do to a program: no wish changes the search, the test or its threshold. Words that come from papers
are kept as pairs of plain latin words, never as sentences: they are text of strangers.
"""
from __future__ import annotations

import json
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import numpy as np

from . import adapter_maker as am, adapter_parts as ap, auto_search, economy, hypothesis_language as hl, knowledge, market_models, observer, outside

ORDER, SILENT, KEEP = ("FIX", "DATA", "IDEA", "CODE", "WAIT"), 60, 200
DAY, OLD_LOOK = 86_400_000, 3
OLD_DATA, TOPIC, TOPICS, NEAR = 8, 5, 8, 3
PLAIN = set("""a an the of on in for to and or with by from at via under over into through between beyond without within using based their its is are be can do does when how what why which not new some all more
    one two non via as it that this these those we toward towards theorem theorems conjecture proof bounds bound framework approach method methods model models modeling modelling theory analysis
    study application applications evidence problem problems results note class classes number finite general novel properties property extension extensions dynamics case cases exact large small
    algorithm algorithms systems system random stability distribution distributions classification description design space spaces dimension structure structures estimates estimation existence
    solutions solution equations equation functions function sharp much price prices financial market markets counterexamples limits limit geometry control calibration inference graphs groups group
    binary critical affine quantum machine data learning networks network""".split())
STRONG = {"machine learning", "reinforcement learning", "neural networks", "neural network", "deep learning"}         # of plain words, yet topics


def file_of(directory):
    return am.file_of(directory).with_name("needs.json")


def load(directory):
    file = file_of(directory)
    return json.loads(file.read_text(encoding="utf-8")) if file.exists() else {"needs": {}, "failures": []}


def store(directory, board):
    part = file_of(directory).with_suffix(".part")
    part.write_text(json.dumps(board, ensure_ascii=False, indent=1), encoding="utf-8")
    part.replace(file_of(directory))


def fail(directory, who, exc, now=None):
    """A module tells that it failed; the same failure is counted, not repeated."""
    board = load(directory)
    text = re.sub(r"\d+", "N", f"{type(exc).__name__}: {exc}")[:160]
    board["failures"] = [*board["failures"], {"who": who, "text": text, "at_ms": int((now or time.time()) * 1000)}][-50:]
    store(directory, board)


# ------------------------------------------------------------------ wishes

def topics(papers):
    """[(two words, papers)]: what titles that no field recognises speak of most."""
    count = Counter()
    for p in papers.values():
        if not p["fields"] and not p["wanted"]:
            pieces = [re.findall(r"[a-z][a-z-]*[a-z]", x) for x in re.split(r"[^a-z -]+", p["title"].lower())]        # no pair across a comma
            count.update({f"{a} {b}" for words in pieces for a, b in zip(words, words[1:]) if len(a) + len(b) < 40 and (f"{a} {b}" in STRONG or not {a, b} & PLAIN)})
    return [(k, n) for k, n in sorted(count.items(), key=lambda v: (-v[1], v[0])) if n >= TOPIC][:TOPICS]


def of_knowledge(state):
    for name, n in topics(state["papers"]):
        yield f"topic:{name}", "CODE", "чтение статей", f"Тема «{name}» повторяется в новых статьях, но движок её не узнаёт.", f"статей: {n}", n
    if state["updated"] and len(state["errors"]) > len(knowledge.CATEGORIES) // 2:
        yield "arxiv", "FIX", "чтение статей", "Большая часть разделов arXiv не прочитана.", f"сбоев: {len(state['errors'])}", 50
    z = state.get("zbmath")
    if z and z["tried"] - z["updated"] > 2 * 24 * 3600:
        yield "zbmath", "FIX", "чтение статей", "zbMATH Open не отвечает больше двух суток.", "; ".join(z["errors"][:1]), 50
    r = state.get("repec")
    if r and r["tried"] - r["updated"] > 4 * 24 * 3600:
        yield "repec", "FIX", "чтение статей", "Выпуски RePEc (экономика) не читаются больше четырёх суток.", "; ".join(r["errors"][:1]), 50


def of_translators(state, made):
    have, asked = Counter(a["field"] for a in made["adapters"]), Counter(f for p in made["asked"] for f in ap.fields_of(p))
    about = Counter(f for p in state["papers"].values() for f in knowledge.fields(p))
    for name, f in knowledge.WANTED_IDS.items():
        if asked[f] and have[f] < am.FIRST:
            yield f"part:{f}", "CODE", "сборка переводчиков", f"Для области «{name}» не хватает математических действий: цепочки не проходят экзамен.", f"проверено цепочек: {asked[f]}, принято: {have[f]}", 10 + about[f]
        own = {k for k, p in ap.PARTS.items() if f in p.of}
        read = [p for p in state["papers"].values() if f in knowledge.fields(p) and "tools" in p and p.get("text", True)]           # a bare title cannot name a tool
        known = sum(bool(own & set(p["tools"])) for p in read)
        if len(read) >= 10 and known < len(read) / 5:
            yield f"tools:{f}", "CODE", "сборка переводчиков", f"Статьи об области «{name}» почти не говорят о тех действиях, которые движок для неё знает: нужны новые.", f"статей: {len(read)}, со знакомыми действиями: {known}", len(read)


def of_data(atoms, until_ms, now_ms, outside_ms=None):
    if outside_ms and now_ms - outside_ms > (OLD_DATA + 1) * DAY:
        yield "outside", "DATA", "данные рынка", "Записи других бирж перестали обновляться.", f"дней: {(now_ms - outside_ms) / DAY:.0f}", 50
    age = (now_ms - until_ms) / DAY
    if age > OLD_DATA:
        yield "export", "DATA", "данные рынка", "Выгрузка истории для движка устарела: её нужно сделать заново, иначе гипотезы не проверяются на новых минутах.", f"дней: {age:.0f}", 60
    share = {}
    for word, x in atoms.items():
        share.setdefault(word.split("@")[0], []).append(float(np.isfinite(x).mean()))
    share = {k: float(np.mean(v)) for k, v in share.items()}
    dead = [k for k, v in sorted(share.items()) if v < .01]
    if dead:
        yield "dead:" + ",".join(dead), "DATA", "данные рынка", "Величины пусты на всей истории: " + ", ".join(hl.words(k if k.startswith("TABLE.") else f"{k}@60") for k in dead) + ".", f"величин: {len(dead)}", 40
    short = [k for k, v in share.items() if .01 <= v < .7]
    if short:
        yield "short", "DATA", "данные рынка", "Часть величин (в основном стакан) известна меньше чем на 70 % истории: гипотезы о них проверяются на коротком сроке.", f"величин: {len(short)}, в среднем известно {np.mean([share[k] for k in short]):.0%}", 20


def of_economy(seen):
    """``seen``: ``economy.state``."""
    if seen is None:
        yield "economy", "DATA", "данные экономики", "Экономические показатели (ставки, доллар, индекс страха, ликвидность) не загружены.", "нет файла", 50
        return
    failed, age = seen
    if failed:
        yield "economy:" + ",".join(f.split(":")[0] for f in failed), "FIX", "данные экономики", "Часть источников экономических показателей не ответила.", "; ".join(failed)[:300], 50
    if age > 21:
        yield "economy:old", "DATA", "данные экономики", "Экономические показатели перестали обновляться.", f"дней: {age:.0f}", 50
    yield ("economy:calendar", "DATA", "данные экономики", "Нет точного времени выхода инфляции и занятости в США: сайт статистики не отвечает программам. Нужен файл с датами выпусков или другой открытый источник.",
           "дни решений ФРС есть, дней инфляции и занятости нет", 30)


def of_loading(directory, now_ms):
    state = outside.forced_state(directory)
    left = (now_ms - state["at"]) / DAY
    if left > OLD_DATA + 1:
        yield "forced", "WAIT", "данные рынка", "История ликвидаций ещё загружается: биржа отдаёт её медленно. Величины о ликвидациях включатся, когда она станет полной.", f"загружено до {datetime.fromtimestamp(state['at'] / 1000, timezone.utc):%d.%m.%Y}", 30


def of_search(records):
    from scipy.stats import spearmanr
    if len(records) >= 50:
        r, p = spearmanr([x["rule"]["t"] for x in records], [x["walk_forward"]["t"] for x in records], alternative="greater")
        if not p < .05:
            yield ("foresight", "IDEA", "поиск гипотез", "Сила находки в поиске не предсказывает её результат на проверке. Новые формулы из тех же данных вряд ли помогут: нужны сведения другого рода или другая постановка вопроса.",
                   f"гипотез: {len(records)}, связь: {r:.2f}, p: {p:.2f}", 100)
    from scipy.stats import norm
    near = sorted((x for x in records if x["walk_forward"]["p"] < .05 and not x["confirmed"] and x["walk_forward"]["t"] > 0), key=lambda x: x["walk_forward"]["p"])[:NEAR]
    for x in near:
        w = x["walk_forward"]
        needed = w["trades"] * (norm.isf(w["needed_p"]) / w["t"]) ** 2
        yield (f"wait:{x['strategy']}", "WAIT", "проверка гипотез", f"{x['strategy']} близка к порогу. Если преимущество настоящее и не меньше, чем на проверке, для вывода нужно примерно {needed:.0f} новых сделок.",
               f"вероятность случайности: {w['p']:.2%}, новых сделок накоплено: {x['fresh'].get('trades') or 0}", 10)


def of_observer(seen, now_ms):
    if not seen:
        return
    names = {"DATA": "целостность данных", "TRADES": "симулятивные сделки", "STATISTICS": "статистика", "LINKS": "связи модулей"}
    for c in seen["checks"]:
        if not c["ok"]:
            yield f"observer:{c['key']}:{c['group']}", "FIX", f"наблюдатель: {names[c['group']]}", f"{c['text']}: не сходится {c['bad']} из {c['counted']}.", c["why"][:300], 90
    age = (now_ms - seen["made_ms"]) / DAY
    if age > OLD_LOOK:
        yield "observer:old", "FIX", "наблюдатель", "Наблюдатель давно не проверял данные и сделки.", f"дней: {age:.0f}", 80


def of_failures(board, now_ms):
    count = Counter((f["who"], f["text"]) for f in board["failures"] if now_ms - f["at_ms"] < 7 * DAY)
    for (who, text), n in count.items():
        yield f"fail:{who}:{text}", "FIX", who, f"Модуль сообщает о сбое: {text}", f"раз за неделю: {n}", 70 + n


def collect(directory, world, records, state, now=None):
    """The board as it is now: new wishes are added, those whose cause is gone are closed."""
    now_ms, board, made = int((now or time.time()) * 1000), load(directory), am.load(directory)
    seen = {}
    for source in (of_failures(board, now_ms), of_data(world.lang.atoms, int(world.m["t"][-1]), now_ms, outside.until(directory)), of_loading(directory, now_ms), of_economy(economy.state(directory)), of_observer(observer.load(directory), now_ms), of_search(records), auto_search.wishes(directory), market_models.wishes(directory), of_translators(state, made), of_knowledge(state)):
        for key, kind, who, text, why, weight in source:
            seen[key] = {"kind": kind, "who": who, "text": text, "why": why, "weight": weight}
    for key, w in seen.items():
        old = board["needs"].get(key)
        if old and old.get("answered_ms") and now_ms - old["answered_ms"] < SILENT * DAY:
            continue
        first = old["first_ms"] if old and old["state"] == "open" else now_ms
        board["needs"][key] = {**w, "state": "open", "first_ms": first, "last_ms": now_ms}
    for key, n in board["needs"].items():
        if n["state"] == "open" and key not in seen:
            n.update(state="gone", closed_ms=now_ms)
    kept = sorted(board["needs"].items(), key=lambda v: (v[1]["state"] == "open", v[1]["last_ms"]), reverse=True)[:KEEP]
    board["needs"] = dict(kept)
    store(directory, board)
    return board


def listed(board):
    """Open wishes, the most urgent kind and the heaviest first."""
    return sorted(({"key": k, **n} for k, n in board["needs"].items() if n["state"] == "open"), key=lambda n: (ORDER.index(n["kind"]), -n["weight"], n["key"]))


def answer(directory, key, text):
    board = load(directory)
    if key not in board["needs"]:
        raise SystemExit(f"no such wish: {key}")
    board["needs"][key].update(state="answered", answer=text, answered_ms=int(time.time() * 1000))
    store(directory, board)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) == 3 and sys.argv[1] == "show":
        for n in listed(load(sys.argv[2])):
            print(f"[{n['kind']}] {datetime.fromtimestamp(n['first_ms'] / 1000, timezone.utc):%Y-%m-%d} {n['text']} ({n['why']}) key={n['key']}")
    elif len(sys.argv) == 5 and sys.argv[1] == "answer":
        answer(*sys.argv[2:])
    else:
        raise SystemExit(__doc__)
