# Data pro dashboard Tikaro

Jednou týdně (v pondělí ráno) stáhne marketingová data a nahraje je jako `marketing.json` přes FTP na web,
odkud si je načte dashboard na tikaro.cz.

| Zdroj | Stav | Co je potřeba |
|---|---|---|
| SmartEmailing | ✅ hotovo | `SMARTEMAILING_USER`, `SMARTEMAILING_API_KEY` |
| Sklik | ✅ hotovo | `SKLIK_TOKEN` |
| Meta Ads, GA4, Google Ads, Heureka | připravujeme | – |
| Nahrání na web (FTP) | čeká na údaje od Bizboxu | `FTP_HOST`, `FTP_USER`, `FTP_PASSWORD`, `FTP_DIR`, `FTP_FILENAME` |

Zdroj bez vyplněných údajů se přeskočí, nic se nerozbije.

## Přístupové údaje (Secrets)

GitHub → tento repozitář → **Settings → Secrets and variables → Actions → New repository secret**.
Název musí přesně odpovídat (velká písmena, podtržítka).

| Název | Co do něj | Kde to najdu |
|---|---|---|
| `SMARTEMAILING_USER` | e-mail, kterým se přihlašuješ do SmartEmailingu | – |
| `SMARTEMAILING_API_KEY` | API klíč | SmartEmailing → Nastavení účtu → API klíče |
| `SKLIK_TOKEN` | API token | Sklik → Nastavení (vpravo nahoře u jména) → dole na stránce „API klíč“ |
| `FTP_HOST` | adresa FTP serveru | od Bizboxu |
| `FTP_USER` / `FTP_PASSWORD` | jméno a heslo k FTP | od Bizboxu |
| `FTP_DIR` | složka na FTP, kam se soubor nahraje | od Bizboxu |
| `FTP_FILENAME` | název souboru, ideálně náhodný, např. `m-7f3k9q2x8m.json` | vymysli si |

Hodnoty secrets po uložení nikdo neuvidí (ani ty) - jdou jen přepsat.

## Ruční spuštění a kontrola

**Actions → Data pro dashboard → Run workflow.** Za 1–2 minuty:
- zelená fajfka = vše prošlo; v detailu běhu je dole ke stažení `marketing-json` (kontrola, co se stáhlo),
- červený křížek = klikni na běh a v logu je napsané, který zdroj selhal a proč.

## Kontrola po prvním běhu

Porovnej v dashboardu (stránka Sklik) náklady za pár dní s tím, co ukazuje přímo Sklik.
Sklik vrací částky v haléřích a skript je dělí 100. Kdyby čísla vyšla 100× menší/větší,
přidej secret `SKLIK_MONEY_DIVISOR` s hodnotou `1`.

Tržby ze SmartEmailingu se převádí na částky **bez DPH** (÷ 1,21), aby seděly s ostatními tržbami v dashboardu.
