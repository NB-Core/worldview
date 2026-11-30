# Persistenz-Ebene („Wie lange bleibt ein Indikator extrem?“)

Reine Anzeige unter `/persistence`. Fließt **nicht** in Worldview Score,
Quadranten oder Flags ein. Liest die Datenbank ausschließlich read-only
(`mode=ro`); Beobachtungen werden nie verändert.

## Was gemessen wird

* **Fixes Perzentil**: jeder Wert gegen die *gesamte* Reihe 2008–heute.
  Expandierende/rollierende Perzentile lassen eine lange Extremphase zur
  eigenen Referenz werden („die Phase normalisiert sich selbst“). Preis:
  Look-ahead — beschreibend, nicht das damals Wissbare.
* **Trendende Preisreihen** (Indizes, ETFs, Einzelwerte, BTC, Metalle) werden
  vorher in 1-Jahres-Renditen umgerechnet, sonst misst das Perzentil nur Zeit.
  Liste: `config/persistence.yaml` → `yoy_return`.
* **Episoden mit Hysterese**: Eintritt an der Flag-Schwelle (Default 90/10),
  Austritt erst 10 Punkte weiter innen.
* **Dauer-Rang**: länger als x % aller früheren, abgeschlossenen Episoden
  desselben Indikators und derselben Seite.
* **Exzessfläche**: Σ (Abstand jenseits Schwelle × Tage) — „knapp drüber,
  aber lange“ vs. „weit drüber, aber kurz“.
* **Bedingte Statistik**: frühere Episoden, die mindestens so lang liefen —
  wie lange noch, und S&P-500-Rendite 3/6/12 Monate danach. Wenige
  unabhängige Episoden seit 2008 → beschreibend, keine Prognose.

## Spezialindikatoren

| Indikator | Idee | Hinweis |
|---|---|---|
| Zinskurven-Inversion (2s10s, 3m10y) | Dauer der Inversion, Zeit seit Ende | Rohwerte, Lücken ≤ 30 Tage verbunden |
| Syndrom (überbewertet/überkauft/überbullish) | Wie viele Extreme gleichzeitig | Eigene Definition, angelehnt an Hussman |
| Beschleunigung | Krümmung von log(Preis), „super-exponentiell“ | Vereinfachter Proxy, **kein LPPLS-Fit**; t-Stat unkalibriert |
| 2-Jahres-Run-ups | +100 % in 2 Jahren | Greenwood/Shleifer/You, „Bubbles for Fama“ |
| Blockbreite | Anteil Kennzahlen eines Blocks ≥ 75. Perzentil | Episoden: Hysterese, 14-Tage-Lücken verbunden, < 14 Tage verworfen |
| Drawdowns ≥ 10 % | Hoch → Tief → Erholung (S&P 500, Stoxx 600) | Erste Beobachtung 2008 ist kein echtes Hoch |

## Krisen und Kippzeitpunkte

`config/events.yaml` — Krisen (Spannen), Rezessionen (NBER/CEPR) und
Einzelereignisse. Hoch-/Tief-Daten wurden gegen die gespeicherten Kursreihen
geprüft. Nach 2025-06 ist nichts eingetragen: neuere Ereignisse von Hand
ergänzen. Die Markierungen erscheinen auf allen Zeitreihen von `/persistence`
und `/history` (ein-/ausschaltbar).
