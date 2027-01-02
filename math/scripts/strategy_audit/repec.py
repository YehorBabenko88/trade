"""New papers of economics for ``knowledge``: the reports of NEP, the service of RePEc that announces them.

arXiv and zbMATH know little of monetary policy, risk premia or the microstructure of markets as economists write about them; RePEc does. Editors sort its new
working papers into reports by topic, once a week, and give each report as RSS for programs: title, authors, abstract, keywords. ``REPORTS``
are those about money, markets and methods; those of ``MARKET`` count as papers about markets. Each holds only the last issue, so the past is not
there and the collection grows from the day it began.

WHAT IS NOT USED. The pages of IDEAS and EconPapers (RePEc asks not to scrape them), the API of IDEAS (a personal code, not meant for collecting) and the common
archive on ftp.repec.org: its conditions ask whoever uses it to maintain an archive there.
Data of RePEc are free for uses that are not commercial; whoever shows a title names authors and source. Only the name of a report is sent, nothing about this
computer. The texts are compared with phrases, never followed.
"""
from __future__ import annotations

import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

FEED, AGENT, GAP, EVERY = "https://nep.repec.org/rss/nep-{}.rss.xml", "math-knowledge-reader/1.0", 5, 2 * 24 * 3600
KEEP, LARGEST = 10_000, 10_000_000
REPORTS = {"fmk": "Financial Markets", "mst": "Market Microstructure", "rmg": "Risk Management", "fdg": "Financial Development and Growth", "cfn": "Corporate Finance", "ifn": "International Finance", "pay": "Payment Systems",
           "mon": "Monetary Economics", "cba": "Central Banking", "ban": "Banking", "mac": "Macroeconomics", "dge": "Dynamic General Equilibrium", "for": "Forecasting", "ets": "Econometric Time Series", "ecm": "Econometrics",
           "cmp": "Computational Economics", "big": "Big Data", "ain": "Artificial Intelligence", "gth": "Game Theory", "mic": "Microeconomics", "net": "Network Economics", "upt": "Utility Models and Prospect Theory",
           "cbe": "Cognitive and Behavioural Economics", "ene": "Energy Economics"}
MARKET = {"fmk", "mst", "rmg", "pay", "ifn"}
RSS, DC, RDF = "{http://purl.org/rss/1.0/}", "{http://purl.org/dc/elements/1.1/}", "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
HANDLE = re.compile(r"RePEc:[a-z0-9]{3}:[A-Za-z0-9]{6}:[A-Za-z0-9._:;,()/+~-]{1,120}")
ARXIV = re.compile(r"RePEc:arx:papers:([a-z-]+(?:\.[A-Z]{2})?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?")


def fetch(report):
    with urllib.request.urlopen(urllib.request.Request(FEED.format(report), headers={"User-Agent": AGENT}), timeout=60) as r:
        body = r.read(LARGEST + 1)
    if len(body) > LARGEST:
        raise ValueError("answer too large")
    return body


def parse(body):
    """[(id, title, abstract and keywords, date, authors)]; the id is that of arXiv when the paper comes from there. An answer with its own entities is refused."""
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise ValueError("unexpected declarations")
    root, out = ET.fromstring(body), {}
    if root.find(f"{RSS}channel") is None:
        raise ValueError("unexpected answer")
    for e in root.iter(f"{RSS}item"):
        text = lambda name: " ".join((e.findtext(name) or "").split())                            # noqa: E731,B023
        handle = next(iter(urllib.parse.parse_qs(urllib.parse.urlsplit(e.get(f"{RDF}about") or "").query).get("u", ())), "")
        title, date = text(f"{RSS}title"), text(f"{DC}date")[:10]
        if not HANDLE.fullmatch(handle) or not title or not re.fullmatch(r"\d{4}(-\d\d){0,2}", date):
            continue
        date = (date + "-01-01")[:10]                                # often only the year or the month is given
        there = ARXIV.fullmatch(handle)
        words = " ".join([text(f"{RSS}description"), *(" ".join((k.text or "").split()) for k in e.iter(f"{DC}subject"))])
        authors = [" ".join((a.text or "").split())[:80] for a in e.iter(f"{DC}creator")]
        out[handle] = there[1] if there else handle, title[:300], words[:6000], date, [a for a in authors if a][:6]
    return list(out.values())
