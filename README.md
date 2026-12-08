# Data pro dashboard Tikaro

Jednou týdně (v pondělí ráno) stáhne marketingová data, **zašifruje je** a uloží do tohoto repozitáře
jako `data/marketing.enc.json`. Dashboard na tikaro.cz si soubor stáhne a rozšifruje klíčem,
který zná jen šablona na Bizboxu. Bez klíče je soubor nečitelný, proto může být repozitář veřejný.

| Zdroj | Stav | Co je potřeba |
|---|---|---|
| SmartEmailing | ✅ | `SMARTEMAILING_USER`, `SMARTEMAILING_API_KEY` |
| Sklik | ✅ | `SKLIK_TOKEN` (API Drak) |
| Šifrování | ✅ | `DATA_KEY` |
| Meta Ads | ✅ | `META_TOKEN`, `META_AD_ACCOUNTS` |
| GA4 | ✅ | `GA4_CREDENTIALS`, `GA4_PROPERTY_IDS` |
| Google Ads, Heureka | připravujeme | – |

Zdroj bez vyplněných údajů se přeskočí, nic se nerozbije.

## Přístupové údaje (Secrets)

GitHub → tento repozitář → **Settings → Secrets and variables → Actions → New repository secret**.

| Název | Co do něj | Kde to najdu |
|---|---|---|
| `SMARTEMAILING_USER` | e-mail, kterým se přihlašuješ do SmartEmailingu | – |
| `SMARTEMAILING_API_KEY` | API klíč | SmartEmailing → Nastavení účtu → API klíče |
| `SKLIK_TOKEN` | API token (API Drak) | Sklik → Nastavení → dole „API klíč“ |
| `META_TOKEN` | token systémového uživatele (oprávnění ads_read) | Meta Business → Nastavení → Systémoví uživatelé → Vygenerovat token |
| `META_AD_ACCOUNTS` | ID reklamních účtů s trhem, např. `123456789:CZ, 987654321:SK` | Správce reklam → v adrese `act=…` |
| `GA4_CREDENTIALS` | celý obsah JSON klíče servisního účtu | Google Cloud → Servisní účty → Klíče → Přidat klíč (JSON) |
| `GA4_PROPERTY_IDS` | ID služeb GA4 s trhem, např. `123456789:CZ, 234567890:SK` | GA4 → Administrace → Podrobnosti o službě |
| `DATA_KEY` | dlouhé heslo (aspoň 30 znaků, náhodné) | vymysli si / vygeneruj ve správci hesel |

**Stejné `DATA_KEY` vlož do šablony dashboardu v Bizboxu** (`{%- set DATA_KEY = '...' -%}`).
Když ho kdykoli změníš, změň ho na obou místech.

## Adresa dat pro dashboard

```
https://raw.githubusercontent.com/<uživatel>/<repozitář>/main/data/marketing.enc.json
```
Tuto adresu dej do šablony do `DATA_URL`.

## Ruční spuštění a kontrola

**Actions → Data pro dashboard → Run workflow.** Za 1–2 minuty:
- zelená fajfka = vše prošlo, v repozitáři se objeví/aktualizuje `data/marketing.enc.json`,
- červený křížek = klikni na běh, v logu je napsané, který zdroj selhal a proč.

## Poznámky k datům

- **Meta Ads:** nákupy = `omni_purchase` (jinak `purchase`), hodnota konverzí převedena na bez DPH (÷ 1,21).
- **GA4:** relace, uživatelé, zapojení a nákupy po dnech a výchozích skupinách kanálů.

- **Sklik:** náklady chodí v haléřích (÷ 100), hodnota konverzí už v Kč. Kdyby nesouhlasily se Sklikem,
  secret `SKLIK_MONEY_DIVISOR` / `SKLIK_VALUE_DIVISOR` (výchozí 100 / 1) je přepíše.
- **SmartEmailing:** tržby se převádí na částky bez DPH (÷ 1,21). Dokud je SmartEmailing neměří,
  dashboard místo nich ukazuje prokliky.
- **Trh** (CZ/SK/PL/HU) se bere z předpony názvu kampaně (`CZ_…`, `SK_…`).
- **Štítky** = štítky automatizací ze SmartEmailingu + krátké části názvu kampaně psané velkými písmeny
  (`CZ_B2C_TIK_…` → B2C, TIK).
