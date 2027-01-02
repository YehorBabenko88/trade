"""One language for all spaces: every number becomes its place among its own past, and places can be joined.

ADAPTER. ``places`` replaces a value by its rank among the values of the 180 days before (the list is renewed weekly):
-1 the lowest, 1 the highest, NaN unknown. After that a curvature, a Levy area and a funding rate are of one kind, and
any connector may take any of them: this is what lets fields meet that have no common unit.

WORDS. ``SPACE.output@minutes`` is a word (``ROUGH.price_delta@60``), ``TABLE.name`` an indicator of ``run_untouched``.
CONNECTORS (a, b are words or sentences):
    MEET(a,b)      both on the same side: the weaker of the two, otherwise 0
    DIVERGE(a,b)   a less b: one field sees what the other does not
    PRODUCT(a,b)   interaction: the sign of one turns the other
    WHEN(a,b)      a, only while b is in its upper half;  UNLESS(a,b)  a, only while b is in its lower half
    REST(a,b)      a less its projection on b, learned on the 180 days before
    LEADS(a,b)     Levy area of the path (a, b) over the last day: which of the two FIELDS goes first
    BIND(a,b)      correlation of the two over the last day: are the fields connected now
    TURN(a)        change of a over 4 hours
    GLUE(a)        one word on all scales: its mean when all agree in sign, otherwise 0 (sections that glue together)
A sentence is a nested tuple; ``write`` and ``read`` turn it into text and back, ``words`` into Russian.
"""
from __future__ import annotations

import re

import numpy as np
from numba import njit

PAST, RENEW, LEAST = 180 * 48, 7 * 48, 30 * 48                    # moments of half an hour
DAY, HOURS4 = 48, 8
SYMMETRIC = ("MEET", "PRODUCT", "BIND")
PAIRS = ("MEET", "DIVERGE", "PRODUCT", "WHEN", "UNLESS", "REST", "LEADS", "BIND")
SINGLES = ("TURN", "GLUE")


def places(v):
    """Rank in [-1, 1] among the past half year, the same whatever comes later."""
    out = np.full(len(v), np.nan, "f4")
    for a in range(0, len(v), RENEW):
        past = v[max(0, a - PAST):a]
        past = np.sort(past[np.isfinite(past)])
        if len(past) < LEAST or past[0] == past[-1]:
            continue
        now = v[a:a + RENEW]
        r = (np.searchsorted(past, now, side="left") + np.searchsorted(past, now, side="right")) / len(past) - 1
        out[a:a + RENEW] = np.where(np.isfinite(now), r, np.nan)
    return out


@njit(cache=True)
def _leads(a, b, n):
    """Levy area of the last ``n`` steps of the path (a, b) over the sizes of both (missing: no signal)."""
    out = np.full(len(a), np.nan)
    for k in range(n, len(a)):
        x = y = area = xx = yy = 0.0
        ok = True
        for i in range(k - n + 1, k + 1):
            dx, dy = a[i] - a[i - 1], b[i] - b[i - 1]
            if not (np.isfinite(dx) and np.isfinite(dy)):
                ok = False
                break
            area += (x * dy - y * dx) / 2
            x += dx
            y += dy
            xx += dx * dx
            yy += dy * dy
        if ok:
            out[k] = area / np.sqrt(xx * yy) if xx * yy > 1e-12 else 0.0
    return out


@njit(cache=True)
def _moments(a, b, n, shift):
    """Slope of a on b and correlation over ``n`` moments that end ``shift`` before each one."""
    slope, bound = np.full(len(a), np.nan), np.full(len(a), np.nan)
    s = np.zeros(6)
    for k in range(len(a)):
        for sign, i in ((1.0, k - shift), (-1.0, k - shift - n)):
            if i >= 0 and np.isfinite(a[i]) and np.isfinite(b[i]):
                x, y = float(a[i]), float(b[i])
                s[0] += sign
                s[1] += sign * x
                s[2] += sign * y
                s[3] += sign * x * x
                s[4] += sign * y * y
                s[5] += sign * x * y
        if s[0] < .8 * min(n, 1440):
            continue
        va, vb, c = s[3] / s[0] - (s[1] / s[0]) ** 2, s[4] / s[0] - (s[2] / s[0]) ** 2, s[5] / s[0] - s[1] * s[2] / s[0] ** 2
        slope[k] = c / vb if vb > 1e-9 else 0.0
        bound[k] = c / np.sqrt(va * vb) if va > 1e-9 and vb > 1e-9 else 0.0
    return slope, bound


class Language:
    """``atoms``: {word: places}; ``scales``: minutes of a bar that words exist on."""

    def __init__(self, atoms, scales):
        self.atoms, self.scales, self.memory = atoms, scales, {}
        self.fields, self.links = {}, []                             # links: (field, field, weight) that papers join (``knowledge``)
        self.hints = {}                                              # {word: weight} on which the learning leaned (``run_learning.hints``)
        for word in atoms:
            self.fields.setdefault(field(word), []).append(word)

    def value(self, s):
        if isinstance(s, str):
            return self.atoms[s]
        if s not in self.memory:
            if len(self.memory) > 400:
                self.memory.clear()
            self.memory[s] = self._join(s)
        return self.memory[s]

    def _join(self, s):
        kind = s[0]
        if kind == "GLUE":
            x = np.stack([self.atoms[w] for w in self.sections(s[1])])
            return np.where((np.abs(np.sign(x).sum(0)) == len(x)) | ~np.isfinite(x).all(0), x.mean(0), 0).astype("f4")
        a = self.value(s[1])
        if kind == "TURN":
            out = np.full(len(a), np.nan, "f4")
            out[HOURS4:] = (a[HOURS4:] - a[:-HOURS4]) / 2
            return out
        b = self.value(s[2])
        known = np.isfinite(a) & np.isfinite(b)
        if kind == "MEET":
            x = np.where(np.sign(a) == np.sign(b), np.sign(a) * np.minimum(np.abs(a), np.abs(b)), 0)
        elif kind == "DIVERGE":
            x = (a - b) / 2
        elif kind == "PRODUCT":
            x = a * b
        elif kind in ("WHEN", "UNLESS"):
            x = np.where((b > 0) == (kind == "WHEN"), a, 0)
        elif kind == "REST":
            x = a - _moments(a, b, PAST, 1)[0] * b
        elif kind == "LEADS":
            x = _leads(a, b, DAY)
        elif kind == "BIND":
            x = _moments(a, b, DAY, 0)[1]
        else:
            raise ValueError(kind)
        return np.where(known, x, np.nan).astype("f4")

    def sections(self, word):
        root = word.split("@")[0]
        return [f"{root}@{w}" for w in self.scales]


def field(word):
    return word.split(".")[0].split("_")[0]


def leaves(s):
    return [s] if isinstance(s, str) else [x for part in s[1:] for x in leaves(part)]


def size(s):
    return 1 if isinstance(s, str) else 1 + sum(size(p) for p in s[1:])


def fields(s):
    return tuple(sorted({field(w) for w in leaves(s)}))


def canonical(s):
    """The one way to write a sentence whose order does not matter."""
    if isinstance(s, str):
        return s
    parts = [canonical(p) for p in s[1:]]
    if s[0] == "GLUE":
        parts = [parts[0].split("@")[0] + "@5"]
    return (s[0], *(sorted(parts, key=write) if s[0] in SYMMETRIC else parts))


def write(s):
    return s if isinstance(s, str) else f"{s[0]}({','.join(write(p) for p in s[1:])})"


def read(text):
    tokens = re.findall(r"[A-Za-z0-9_.@]+|[(),]", text)

    def one(k):
        name = tokens[k]
        if k + 1 >= len(tokens) or tokens[k + 1] != "(":
            return name, k + 1
        parts, k = [], k + 2
        while True:
            part, k = one(k)
            parts.append(part)
            if tokens[k] == ")":
                break
            k += 1
        if name not in PAIRS + SINGLES or len(parts) != (2 if name in PAIRS else 1):
            raise ValueError(text)
        return (name, *parts), k + 1
    s, k = one(0)
    if k != len(tokens) or write(s) != text:
        raise ValueError(text)
    return s


FIELD_WORDS = {
    "LADDER": "футпринт", "PLACES": "другие биржи", "FORCED": "ликвидации", "CROWD": "крупные игроки и толпа", "NEWS": "новости", "ECON": "экономика",
    "RIEMANN": "риманова геометрия", "FISHER": "геометрия Фишера", "ROUGH": "сигнатуры путей", "ALGEBRA": "алгебраические кривые", "TOPOLOGY": "топология",
    "OPERATOR": "оператор Купмана", "INFORMATION": "теория информации", "TRANSPORT": "оптимальный транспорт", "MATRIX": "спектр матриц", "FRACTAL": "фракталы",
    "CURVE": "геометрия кривой", "SPHERE": "углы на сфере", "HAWKES": "самовозбуждение", "TAILS": "хвосты распределения", "SPECTRUM": "гармоники (характеры)",
    "ZEROS": "нули пути", "ZETA": "следы и дзета-функция переходов", "GRAPH": "графы видимости", "RECUR": "рекуррентность", "WAVE": "вейвлеты",
    "TURNPI": "поворот π", "TORTUOSITY": "извилистость", "FIBONACCI": "числа Фибоначчи",
    "GOLDEN": "золотое сечение", "DIMENSION": "размерность графика", "TAKENS": "вложение Такенса",
    "LYAPUNOV": "конечновременное расхождение", "SHANNON": "энтропия Шеннона",
    "COPULA": "копулы", "CHANGE": "точка перелома", "DIFFUSION": "диффузия", "TROPICAL": "тропическая алгебра", "FLUID": "течение жидкости", "MARKET": "сырой поток", "TABLE": "рыночный показатель"}
OUTPUT_WORDS = {
    "RIEMANN.distance": "насколько изменилась связь потоков", "RIEMANN.expansion": "расширение объёма колебаний", "RIEMANN.along_price": "изменение колебаний цены",
    "RIEMANN.price_delta": "изменение связи цены с дельтой", "FISHER.price": "сдвиг закона движения цены", "FISHER.delta": "сдвиг закона дельты",
    "ROUGH.price_delta": "цена опережает дельту", "ROUGH.price_volume": "цена опережает объём", "ROUGH.delta_volume": "дельта опережает объём",
    "ROUGH_OI.price_oi": "цена опережает открытый интерес", "ROUGH_OI.delta_oi": "дельта опережает открытый интерес",
    "ROUGH_BOOK.price_book": "цена опережает стакан", "ROUGH_BOOK.price_eaten": "цена опережает съедание заявок",
    "ALGEBRA.off_curve": "цена выше своей кривой с дельтой", "ALGEBRA.fits": "несоответствие кривой второго порядка", "ALGEBRA.kind": "вид кривой: от эллипса к гиперболе",
    "TOPOLOGY.entropy": "разнообразие впадин цены", "TOPOLOGY.main_valley": "доля главной впадины", "TOPOLOGY.winding": "обороты цены по циклу",
    "OPERATOR.forecast": "прогноз линейного оператора", "OPERATOR.radius": "устойчивость движения", "OPERATOR.rotation": "колебательность",
    "INFORMATION.entropy": "непредсказуемость порядка", "INFORMATION.irreversible": "необратимость во времени", "INFORMATION.delta_leads": "дельта сообщает о цене",
    "TRANSPORT.cost": "перенос распределения движений", "TRANSPORT.shape": "изменение формы распределения", "TRANSPORT.tails": "перевес больших движений вверх",
    "MATRIX.leading": "единство потоков", "MATRIX.price_delta": "цена и дельта в главной моде", "FRACTAL.hurst": "трендовость (Хёрст)", "FRACTAL.width": "мультифрактальность",
    "CURVE.straight": "прямизна пути", "CURVE.turning": "извилистость пути", "CURVE.torsion": "кручение пути", "SPHERE.angle": "поворот состояния рынка",
    "HAWKES.branching": "цепная реакция больших движений", "HAWKES.up_down": "недавние рывки вверх",
    "TAILS.skewness": "перекос движений вверх", "TAILS.kurtosis": "тяжесть хвостов", "TAILS.shortfall": "худшие движения слабее лучших",
    "SPECTRUM.entropy": "разнообразие гармоник", "SPECTRUM.slow": "доля медленных гармоник", "SPECTRUM.next": "куда идёт главная гармоника",
    "ZEROS.repulsion": "отталкивание нулей", "ZEROS.count": "частота нулей", "ZETA.stays": "след: состояние держится", "ZETA.returns": "след квадрата: возврат через шаг",
    "ZETA.up_repeats": "рост повторяется чаще падения",
    "GRAPH.peaks_valleys": "вершины видят дальше впадин", "GRAPH.hub": "вес главной вершины", "GRAPH.horizon": "сверху от цены открыто больше, чем снизу",
    "RECUR.repeats": "ход повторяется отрезками", "RECUR.recent": "похоже на недавнее, а не на давнее", "WAVE.fine": "доля мелкой ряби", "WAVE.coarse": "доля крупных волн",
    "WAVE.last_step": "последний крупный шаг", "COPULA.tails": "цена и дельта вместе в крайностях", "COPULA.up_down": "связь в росте сильнее, чем в падении",
    "CHANGE.size": "величина последнего перелома", "CHANGE.since": "давность перелома", "DIFFUSION.pull": "притяжение к среднему", "DIFFUSION.push": "толчок в нынешнем месте",
    "DIFFUSION.noise_below": "внизу шумнее, чем вверху", "TROPICAL.habit": "сила главной привычки", "TROPICAL.up_down": "привычка расти сильнее привычки падать",
    "FLUID.pressure": "куда цена вернётся, когда давление ордеров спадёт", "FLUID.ahead": "цена ушла дальше, чем толкали ордера", "FLUID.thin": "вязкость упала: цена легче сдвигается",
    "TURNPI.total": "угол поворота за три последних шага в единицах π",
    "TURNPI.near_pi": "расстояние последнего поворота от π", "TURNPI.near_three_quarters_pi": "контроль: расстояние от 3π/4",
    "TURNPI.near_five_quarters_pi": "контроль: расстояние от 5π/4", "TURNPI.endpoint_near_pi": "расстояние угла крайних направлений от π",
    "TORTUOSITY.price": "логарифм отношения длины пути цены к хорде",
    "TORTUOSITY_SPACE.space": "логарифм отношения длины пространственного пути к хорде",
    "FIBONACCI.price_ratio": "отношение ценовой коррекции к импульсу", "FIBONACCI.time_ratio": "отношение длительностей коррекции и импульса",
    "FIBONACCI.price_distance": "расстояние отката от уровней Фибоначчи", "FIBONACCI.price_placebo": "контроль: расстояние отката от равномерных уровней",
    "FIBONACCI.time_distance": "относительное расстояние длительности коррекции от чисел Фибоначчи",
    "FIBONACCI.time_placebo": "контроль: расстояние длительности от альтернативных чисел",
    "GOLDEN.distance": "расстояние коррекции от φ или 1/φ", "GOLDEN.placebo": "контроль: расстояние коррекции от 1/2 или 2",
    "DIMENSION.box_graph": "наклон коробочной размерности на конечных масштабах",
    "TAKENS.analog_move": "ход после ближайшего исторического аналога", "TAKENS.neighbor_distance": "расстояние до ближайшего аналога в фазовом пространстве",
    "LYAPUNOV.finite_time": "средний логарифмический рост расстояний за бар",
    "SHANNON.sign_entropy": "энтропия трёх символов хода",
    "FLUID.reynolds": "поток, а не перемешивание", "FLUID.shock": "скорость, которая догоняет цену (Бюргерс)", "FLUID.cascade": "большие движения дробятся на малые"}
STREAM_WORDS = {"move": "ход цены", "range": "размах", "volume": "объём", "delta": "дельта", "trade_size": "размер сделок", "imbalance": "перевес стакана", "depth": "глубина стакана",
                "eaten": "съеденные заявки", "oi": "открытый интерес"}
SCALE_WORDS = {"5": "8 часов", "60": "4 дня", "240": "16 дней"}
TABLE_WORDS = {
    "delta_5m": "дельта 5 мин", "delta_15m": "дельта 15 мин", "delta_60m": "дельта 1 ч", "volume_x": "объём к обычному", "trade_size_x": "размер сделок к обычному", "move_15m": "ход за 15 мин",
    "run": "минут подряд с перевесом", "imbalance": "перевес стакана", "front_left": "остаток заявок сверху", "back_left": "остаток заявок снизу", "eaten_front": "съедено сверху",
    "pulled_front": "снято сверху", "eaten_back": "съедено снизу", "pulled_back": "снято снизу", "refill": "пополнение сверху", "density_front": "размер плотности сверху", "density_back": "размер плотности снизу", "density_age_front": "возраст плотности сверху", "density_age_back": "возраст плотности снизу",
    "wall_front": "плотность сверху", "wall_back": "плотность снизу",
    "ret_1h": "ход за 1 ч", "ret_4h": "ход за 4 ч", "ret_1d": "ход за сутки", "ret_7d": "ход за 7 дней", "volatility_1d": "волатильность суток", "vwap_day": "отклонение от VWAP дня",
    "oi_1h": "открытый интерес за 1 ч", "oi_1d": "открытый интерес за сутки", "funding": "фандинг", "basis": "базис", "lsr": "лонги к шортам", "hour": "час суток", "weekday": "день недели",
    "clusters_1h": "кластерные паттерны за 1 ч", "clusters_4h": "кластерные паттерны за 4 ч", "candles_1h": "свечные паттерны 1ч", "candles_4h": "свечные паттерны 4ч",
    "volatility_rank": "режим волатильности"}
PAIR_WORDS = {"MEET": "{} и {} согласны", "DIVERGE": "{} сильнее, чем {}", "PRODUCT": "{}, умноженное на {}", "WHEN": "{}, когда высоко: {}", "UNLESS": "{}, когда низко: {}",
              "REST": "{} без влияния: {}", "LEADS": "{} опережает: {}", "BIND": "связь за сутки: {} и {}"}

for _word, _text in {
        "LADDER.poc": "главный кластер у верха часа, а не у низа", "LADDER.dense": "скученность объёма в главном кластере", "LADDER.stacks": "имбалансы покупок против продаж",
        "LADDER.edges": "продажи поглощены внизу, а не покупки вверху", "LADDER.shift": "главный кластер поднимается", "LADDER.finish": "незаконченный аукцион внизу, а не вверху",
        "PLACES.american": "премия Coinbase к Binance", "PLACES.american_turn": "изменение премии Coinbase", "PLACES.spot_delta": "дельта спота Binance",
        "PLACES.futures_delta": "дельта фьючерса Binance", "PLACES.spot_share": "доля спота в обороте", "PLACES.american_share": "доля Coinbase в обороте спота", "PLACES.gap": "цена Bybit против Binance",
        "FORCED.size": "объём ликвидаций", "FORCED.side": "ликвидируют шорты, а не лонги", "CROWD.large": "перевес лонгов у крупных", "CROWD.against": "крупные против толпы",
        "CROWD.large_turn": "изменение позиций крупных", "CROWD.interest": "рост открытого интереса Binance",
        "NEWS.crypto": "всплеск статей о крипте", "NEWS.crypto_tone": "тон статей о крипте", "NEWS.headlines": "в заголовках рост, а не падение", "NEWS.rules": "всплеск статей о законах для крипты",
        "NEWS.policy": "всплеск статей о ставках, инфляции, рынках и пошлинах", "NEWS.conflict": "всплеск статей о войне", "NEWS.world_tone": "тон всех новостей мира"}.items():
    OUTPUT_WORDS[f"{_word}_late"], OUTPUT_WORDS[f"{_word}_whole"] = f"{_text}, последняя четверть", f"{_text}, всё время"
for _word, _text in {"rate2": "доходность США на 2 года", "rate10": "доходность США на 10 лет", "real": "реальная доходность США", "curve": "наклон кривой доходности", "hope": "ожидаемая инфляция", "fear": "индекс страха VIX",
                     "euro": "евро к доллару", "liquid": "долларовая ликвидность", "macro": "общий экономический фон"}.items():
    OUTPUT_WORDS |= {f"ECON.{_word}_turn_late": f"{_text}: изменение, последняя четверть", f"ECON.{_word}_turn_whole": f"{_text}: изменение, всё время", f"ECON.{_word}_place_whole": f"{_text}: далеко от среднего за год"}


def words(s, inner=False):
    """The sentence in Russian; each word names the field it comes from."""
    if isinstance(s, str):
        root, _, scale = s.partition("@")
        space, _, name = root.partition(".")
        if space == "TABLE":
            return f"[{table_words(name)}]"
        if space == "MARKET":
            stream, _, part = name.rpartition("_")
            return f"[{STREAM_WORDS[stream]}, {'последнее время' if part == 'late' else 'в среднем'}, окно {SCALE_WORDS[scale]}]"
        return f"[{FIELD_WORDS[field(s)]}: {OUTPUT_WORDS[root]}, окно {SCALE_WORDS[scale]}]"
    if s[0] == "GLUE":
        return "[" + words(s[1])[1:].rsplit(", окно", 1)[0] + ", согласие всех окон]"
    text = f"изменение за 4 ч: {words(s[1], True)}" if s[0] == "TURN" else PAIR_WORDS[s[0]].format(*(words(p, True) for p in s[1:]))
    return f"({text})" if inner else text


def table_words(name):
    if name in TABLE_WORDS:
        return TABLE_WORDS[name]
    kind, tf, side = name.split("_")
    return f"расстояние до {'POC' if kind == 'POC' else 'экстремума'} {tf.replace('H', 'ч').replace('D', 'д').replace('W', 'н')} {'сверху' if side == 'above' else 'снизу'}"


# ------------------------------------------------------------------ inventing sentences

LARGEST = 7


def invent(rng, lang, depth=None):
    """A random sentence: a field first, then a word of it, so that small fields are heard as often as large ones."""
    depth = int(rng.integers(0, 3)) if depth is None else depth
    if depth == 0:
        names = sorted(lang.fields)
        some = lang.fields[names[rng.integers(len(names))]]
        return some[rng.integers(len(some))]
    if rng.random() < .15:
        if rng.random() < .5:
            word = invent(rng, lang, 0)
            if "@" in word:
                return ("GLUE", word)
        return ("TURN", invent(rng, lang, depth - 1))
    return (PAIRS[rng.integers(len(PAIRS))], invent(rng, lang, depth - 1), invent(rng, lang, int(rng.integers(0, depth))))


def bridge(rng, lang):
    """A sentence over a link between two fields that somebody else's work suggests; None when there is none."""
    links = [x for x in lang.links if x[0] in lang.fields and x[1] in lang.fields]
    if not links:
        return None
    weight = np.sqrt([x[2] for x in links])
    a, b, _ = links[rng.choice(len(links), p=weight / weight.sum())]
    if rng.random() < .5:
        a, b = b, a
    word = lambda f: lang.fields[f][rng.integers(len(lang.fields[f]))]                               # noqa: E731
    s = (PAIRS[rng.integers(len(PAIRS))], word(a), word(b))
    return change(rng, lang, s) if rng.random() < .3 else s


def hinted(rng, lang):
    """A sentence with a word the learning from all trades leaned on; None when there is none."""
    known = [w for w in lang.hints if w in lang.atoms]
    if not known:
        return None
    weight = np.array([lang.hints[w] for w in known])
    word = known[rng.choice(len(known), p=weight / weight.sum())]
    return (PAIRS[rng.integers(len(PAIRS))], *((word, invent(rng, lang, 0)) if rng.random() < .5 else (invent(rng, lang, 0), word)))


def places_in(s, at=()):
    """Paths of all parts of a sentence."""
    out = [at]
    if not isinstance(s, str) and s[0] != "GLUE":
        for k, p in enumerate(s[1:], 1):
            out += places_in(p, (*at, k))
    return out


def part(s, at):
    for k in at:
        s = s[k]
    return s


def replace(s, at, new):
    return new if not at else (*s[:at[0]], replace(s[at[0]], at[1:], new), *s[at[0] + 1:])


def change(rng, lang, s, other=None):
    """A neighbour of ``s``: a part exchanged with one of ``other`` or a new one, another connector, or one level more."""
    where = places_in(s)
    at = where[rng.integers(len(where))]
    if other is not None:
        there = places_in(other)
        return replace(s, at, part(other, there[rng.integers(len(there))]))
    old, dice = part(s, at), rng.random()
    if dice < .3 and not isinstance(old, str) and old[0] in PAIRS:
        return replace(s, at, (PAIRS[rng.integers(len(PAIRS))], *old[1:]))
    if dice < .6:
        return (PAIRS[rng.integers(len(PAIRS))], s, invent(rng, lang, 0))
    return replace(s, at, invent(rng, lang, int(rng.integers(0, 2))))


def fair(s):
    """Whether a sentence is worth a test: not too long, nothing joined with itself."""
    if isinstance(s, str):
        return True
    return size(s) <= LARGEST and all(fair(p) for p in s[1:]) and (len(s) < 3 or canonical(s[1]) != canonical(s[2]))
