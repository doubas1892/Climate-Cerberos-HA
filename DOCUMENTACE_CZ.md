# Climate Cerberos pro Home Assistant

**Climate Cerberos** je pokročilá řídicí vrstva nad integrací *Daikin Onecta* (a kompatibilními tepelnými čerpadly / klimatizacemi). Vytváří pro každou místnost virtuální termostat (`climate.smart_<mistnost>`), který se řídí skutečným externím teploměrem v obytné zóně, předpovědí počasí, tarifem elektřiny, solárními zisky (oblačností a výškou slunce), přítomností osob, adaptivním učením fyziky místnosti a zároveň přísně hlídá denní limit API požadavků na Daikin Cloud a chrání kompresor proti cyklování.

---

## Obsah
1. [Jak funguje výpočet cílové teploty](#1-jak-funguje-výpočet-cílové-teploty)
2. [Pokročilý model korekce čidla a adaptivní učení (`learning.py`)](#2-pokročilý-model-korekce-čidla-a-adaptivní-učení-learningpy)
3. [Ochrana tepelného čerpadla proti krátkým cyklům](#3-ochrana-tepelného-čerpadla-proti-krátkým-cyklům)
4. [Správa API rozpočtu (Rate-Limit Budget)](#4-správa-api-rozpočtu-rate-limit-budget)
5. [Automatické určování sezóny](#5-automatické-určování-sezóny)
6. [Detailní přehled všech nastavení](#6-detailní-přehled-všech-nastavení)
   - [Hlavní entity (Core)](#hlavní-entity-core)
   - [Základní teploty (Base temperatures) a živé entity na dashboardu](#základní-teploty-base-temperatures-a-živé-entity-na-dashboardu)
   - [Úpravy a korekce (Adjustments)](#úpravy-a-korekce-adjustments)
   - [Sezóna (Season)](#sezóna-season)
   - [Noční režim (Night mode)](#noční-režim-night-mode)
   - [Kotel (Boiler)](#kotel-boiler)
   - [API rozpočet (API budget)](#api-rozpočet-api-budget)
   - [Chování a ochrany (Behaviour)](#chování-a-ochrany-behaviour)
   - [Nastavení místnosti (Room settings)](#nastavení-místnosti-room-settings)
7. [Přehled všech vytvořených entit v Home Assistantu](#7-přehled-všech-vytvořených-entit-v-home-assistantu)
8. [Přepínač „Pouze sledovat“ (Dry Run)](#8-přepínač-pouze-sledovat-dry-run)

---

## 1. Jak funguje výpočet cílové teploty

Výpočet teploty, která se nakonec odešle do fyzické jednotky Daikin (`unit_setpoint`), probíhá ve třech fázích:

### Fáze A: Základní cíl místnosti (`Core Target`)
Vychází z aktivní sezóny (`heat` / `cool`) a zvoleného profilu místnosti (`comfort`, `eco`, `boost`):

$$\text{Core} = T_{\text{base}}(\text{sezóna}, \text{profil}) + \text{Offset}_{\text{místnost}} + \text{Posun}_{\text{ruční}} + \text{Offset}_{\text{extra}} + \text{Offset}_{\text{noc}} + \text{Tlumení}_{\text{soft}}$$

* **Základní teplota ($T_{\text{base}}$):** Globální výchozí teplota pro daný profil. U profilu **Comfort** ji lze upravovat nejen v nastavení integrace, ale i přímo z dashboardu přes číselné entity `number.climate_cerberos_base_heat_comfort` a `number.climate_cerberos_base_cool_comfort`.
* **Offset místnosti:** Trvalý posun pro konkrétní pokoj (např. `+1.0 °C` v koupelně).
* **Ruční posun (`manual_shift`):** Okamžitá změna provedená uživatelem na kartě `climate.smart_<mistnost>` (v rozsahu `-4.0 °C` až `+4.0 °C`). Resetuje se při změně profilu nebo stiskem tlačítka **`Reset manual offset`** (`button.smart_<mistnost>_reset_manual_offset`).
* **Extra režim (Modifier):** Přičte se, pokud je zapnutá některá z doplňkových entit (např. herní PC, trouba), případně jednotku vypne (podle zvolené akce).
* **Priorita režimů v místnosti (`mode_priority`):** Určuje pořadí vyhodnocení mezi extra režimem, nočním režimem a přítomností (např. zda nepřítomnost potlačí extra režim nebo zda noc ignoruje přítomnost). Pevné bezpečnostní ochrany (otevřené okno, blokace kotle a kill switch `too_hot_off` / `too_cold_off`) mají vždy nejvyšší prioritu.
* **Noční režim:** V noci sníží cíl topení nebo zvýší cíl chlazení.
* **Měkké tlumení (Soft Throttling):** Pokud se teplota v místnosti přiblíží na méně než `1.0 °C` k vypínacímu prahu (`too_hot_off` / `too_cold_off`), systém začne cíl plynule korigovat o `0.5 °C` až `1.5 °C`, aby kompresor ztlumil výkon a necykloval.

### Fáze B: Dynamické posuny (`Soft Shifts`)
K základnímu cíli se přičítají/odčítají chytré optimalizace (při změně pouze těchto faktorů se zápis do jednotky řadí s nejnižší prioritou `OPTIMIZE`):
* **Tarif elektřiny:** Při levném tarifu posune cíl směrem ke komfortu (topí víc / chladí víc – akumulace tepla/chladu), při drahém tarifu směrem k úsporám. *(V noci lze ignorovat).*
* **Předpověď počasí:**
  * *Předchlazení (Pre-cool):* Pokud má teplota v příštích 12 hodinách překročit práh veder, sníží cíl chlazení.
  * *Oteplení (Warm spell):* Pokud se v příštích 12 hodinách výrazně oteplí, zmírní topení, aby se místnost zbytečně nepřetopila.
* **Solární zisky (Oblačnost + Elevace slunce):** Při topení sníží cíl, pokud je slunce dostatečně vysoko nad obzorem (výchozí `> 10°`) a zároveň je nízká oblačnost (`≤ 40 %`).
* **Přítomnost:** Pokud nikdo není doma, posune cíl k úsporám.

Výsledek fází A a B je ohraničen minimální a maximální povolenou teplotou místnosti (`min_temp` až `max_temp`). Toto číslo vidíte v Home Assistantovi jako **cílovou teplotu entity `climate.smart_<mistnost>`**.

### Fáze C: Přepočet pro fyzickou jednotku (`Unit Setpoint`)
Protože fyzická jednotka měří teplotu svým interním čidlem u stropu, přičítá se k vypočtenému cíli **dynamický bias** (zvlášť optimalizovaný pro topení proti přetápění a pro chlazení):

$$\text{Unit Setpoint} = \text{Zaokrouhlit}\Big(\text{Cílová teplota} + \text{Bias},\ \text{krok jednotky}\Big)$$

Hodnota se následně omezí hardwarovými limity jednotky a odešle pouze tehdy, pokud se liší od aktuálního nastavení jednotky alespoň o hodnotu **hystereze zápisu** (`write_hysteresis`).

---

## 2. Pokročilý model korekce čidla a adaptivní učení (`learning.py`)

Vnitřní čidlo klimatizace umístěné pod stropem uvnitř krytu jednotky nevykazuje skutečnou teplotu v obytné zóně. Navíc se tato odchylka mění podle toho, jak intenzivně jednotka topí/chladí a jaké jsou tepelné ztráty domu.

### A) Fyzikální a počasím kompenzovaný bias
1. **Režim topení (ochrana proti přetápění):** Využívá výchozí odchylku jako tlumicí offset (`-3.0 °C` až `+0.5 °C`), přičítá dynamickou odezvu na odchylku pokojové teploty od cíle (`target_room - room_temp`), korekci na chladné venkovní počasí pod `10 °C` (až `+0.5 °C`) a útlum při slunečním svitu (`-0.5 °C`).
2. **Režim chlazení / obecný model:** Kombinuje učený exponenciální průměr (EMA) rozdílu `interní_čidlo - externí_čidlo` (sbíraný v ustáleném stavu min. 10 minut po zápisu) s vlivem venkovní teploty pod `15 °C`, vlivem požadované teploty nad `20 °C` a sluneční korekcí (až `-0.4 °C`).

### B) Adaptivní model místnosti (`AutopilotLearner`)
Každá místnost si průběžně ukládá 48hodinovou telemetrii a každých 15 minut vyhodnocuje 30minutová okna:
* **Odhad odchylky čidla (`beta`) a rozptylu (`beta_std`):** Z klidových stavů jednotky (bez otevřeného okna, boostu nebo nedávného příkazu) určuje skutečný posun čidla s exponenciálním zapomínáním (poločas 14 dní).
* **Tepelná ztráta (`cooling_k`) a solární zisk (`solar_s`):** Z pasivních 30minutových oken odhaduje rychlost chladnutí místnosti vůči venkovní teplotě a vliv slunečního záření.
* **Výkon a šířka pásma jednotky (`gain_g`, `bandwidth_w`):** Z aktivních topných oken určuje tepelný zisk jednotky při daném rozdílu žádané a skutečné teploty.
* **1hodinová predikce a přesnost (`rolling_mae_1h`):** Model předpovídá teplotu v místnosti o 60 minut dopředu a zpětně vyhodnocuje průměrnou absolutní chybu (MAE). Jakmile má model alespoň 24 vzorků a chybu `MAE ≤ 0.25 °C` (`ready_for_control = True`), plynule se míchá do výpočtu korekce podle své spolehlivosti (`confidence_weight`).
* Všechny naučené parametry jsou viditelné v diagnostickém senzoru **`sensor.smart_<mistnost>_learning_diagnostics`** i v atributech termostatu a ukládají se do perzistentního úložiště HA.

---

## 3. Ochrana tepelného čerpadla proti krátkým cyklům

Pokud více vnitřních jednotek sdílí jedno venkovní tepelné čerpadlo, systém sleduje stav celé skupiny jednotek (`any_unit_active`) a brání neefektivnímu cyklování kompresoru:

* **Minimální doba běhu čerpadla (`min_pump_on_minutes`, výchozí `60 min`):** Pokud se čerpadlo spustí po klidovém úseku alespoň `pump_idle_before_run_minutes` (výchozí `30 min`), udržuje se v chodu alespoň jedna jednotka po celou nastavenou dobu.
* **Razantní fallback při přiblížení k cíli:** Pokud se teplota v místnosti přiblíží k požadovanému cíli dříve, než uplyne minimální doba běhu, jednotka se **nevypne**, ale agresivně sníží/zvýší setpoint (`pump_fallback_step_c`), aby kompresor běžel plynule na nízký výkon bez přetápění či přechlazování.
* **Podmínka vypnutí a minimální doba klidu (`min_pump_off_minutes`, výchozí `60 min`):** Po uplynutí minimální doby běhu se vypnutí poslední jednotky povolí jen tehdy, jsou-li teploty v místnostech v bezpečném pásmu (`pump_safe_off_band_c`), aby čerpadlo vydrželo stát alespoň nastavenou minimální dobu klidu. Pokud během fallbacku teplota klesne/stoupne zpět k prahu sepnutí, cyklus ohřevu/chlazení se plynule zopakuje.

---

## 4. Správa API rozpočtu (Rate-Limit Budget)

Daikin Cloud API (Onecta) omezuje počet požadavků na **200 za 24 hodin** (a max. 20 za minutu). Tento limit sdílí samotné dotazování (polling) integrace Daikin Onecta i naše zápisy změn.

**Climate Cerberos** sleduje entitu zbývajících požadavků (`gateway_entity`), automaticky detekuje denní reset limitu a z historie (Recorder) si vypočítá průměrnou hodinovou spotřebu samotného dotazování (pollingu).

### Využitelný rozpočet (`Spendable requests`)
$$\text{Využitelné} = \text{Zbývající} - \text{Rezerva (\%)} - (\text{Polling/h} \times \text{Hodin do resetu})$$

Podle toho, kolik zápisů za hodinu si systém může dovolit (`writes_per_hour`), přepíná mezi 4 režimy:

| Režim | Kdy nastane | Interval mezi zápisy | Hystereze zápisu | Povolené akce |
| :--- | :--- | :--- | :--- | :--- |
| **Normal** | Dostatek požadavků | `1×` (výchozí 10 min) | `1×` (výchozí 0.5 °C) | Všechny (`SAFETY`, `USER`, `COMFORT`, `OPTIMIZE`) |
| **Eco** | Pod hranicí `eco_below` (4/h) | `3×` delší (30 min) | `2×` větší (1.0 °C) | `SAFETY`, `USER`, `COMFORT` (ignoruje drobné optimalizace) |
| **Minimal** | Pod hranicí `minimal_below` (1.5/h) | `6×` delší (60 min) | `3×` větší (1.5 °C) | Pouze `SAFETY` a `USER` |
| **Fallback** | Využitelný rozpočet `≤ 0` | – | – | Jedním zápisem přepne jednotky na jejich vlastní týdenní plán v aplikaci Daikin |

* **Tvrdá rezerva (`HARD_FLOOR = 3`):** Jakmile zbývají poslední 3 požadavky z denního limitu, systém neodešle vůbec nic, aby nezablokoval účet.
* **Prioritní fronta:** Všechny zápisy procházejí společnou frontou s minimálním rozestupem (`write_gap_s`, výchozí 3 s), aby nedošlo k překročení minutového limitu API.

---

## 5. Automatické určování sezóny

Všechny jednotky sdílejí jednu sezónu (`heat`, `cool` nebo `off`), protože tepelné čerpadlo neumí současně v jedné místnosti topit a v jiné chladit. V režimu **Automaticky (`auto`)** se rozhoduje takto:

1. **Topení (`heat`):** Průměrná předpověď na příštích 24 hodin klesne pod `auto_heat_below_avg24` (výchozí `12 °C`).
2. **Chlazení (`cool`):** Průměrná předpověď na 12 hodin stoupne nad `auto_cool_above_avg12` (`22 °C`) **nebo** maximum předpovědi na 12 hodin překročí `auto_cool_above_max12` (`27 °C`).
3. **Přechodné období (mírné počasí):** Pokud předpověď nevyžaduje ani jedno, systém zkontroluje skutečné teploty v místnostech – pokud nejchladnější místnost klesne pod `auto_indoor_heat_below` (`19.5 °C`), zapne topení; pokud nejteplejší překročí `auto_indoor_cool_above` (`25.5 °C`), zapne chlazení.
4. **Ochrana proti přepínání:** Změna sezóny podléhá hysterezi (`auto_margin`, výchozí `1.0 °C`) a minimální době setrvání v jednom režimu (`mode_dwell_hours`, výchozí `6 hodin`).

---

## 6. Detailní přehled všech nastavení

### Hlavní entity (Core)
* **Senzor limitu API (`gateway_entity`):** *Povinné.* Senzor z integrace Daikin Onecta končící na `_gateway_ratelimit_remaining_day`.
* **Entita počasí (`weather_entity`):** Entita `weather.*` podporující hodinovou předpověď (např. Met.no, OpenWeatherMap).
* **Venkovní teploměr (`outdoor_temp_entity`):** Fyzické venkovní čidlo. Zpřesňuje výhled předpovědi i výpočet dynamického biasu.
* **Senzor oblačnosti (`cloudiness_entity`):** Senzor udávající pokrytí oblohy v procentech (`0–100 %`). Vyhlazuje se exponenciálním průměrem.
* **Entita přítomnosti (`presence_entity`):** `binary_sensor`, `person`, `group` nebo `input_boolean` (`on`/`home` = někdo je doma).
* **Entita levného tarifu (`tariff_entity`):** Senzor nízkého tarifu (HDO) nebo levných spotových hodin (`on` = levná elektřina).
* **Invertovat tarif (`tariff_invert`):** Zapněte, pokud je vaše entita v stavu `on` během **drahého** tarifu.

### Základní teploty (Base temperatures) a živé entity na dashboardu
Výchozí cílové teploty pro 3 profily (**Comfort**, **Eco**, **Boost**) zvlášť pro sezónu **Chlazení** a **Topení**. Přepínají se jako *Předvolba (Preset)* na entitě `climate.smart_<mistnost>`.
* Pro profil **Comfort** jsou navíc k dispozici dvě živé číselné entity typu `number` (v kategorii *Konfigurace* na hlavním zařízení *Climate Cerberos*), které lze vložit přímo na dashboard:
  * **`number.climate_cerberos_base_heat_comfort`** – základní komfortní teplota pro topení (`10–35 °C`, krok `0.5 °C`).
  * **`number.climate_cerberos_base_cool_comfort`** – základní komfortní teplota pro chlazení (`10–35 °C`, krok `0.5 °C`).
  * Změna hodnoty se okamžitě propíše do výpočtu všech místností a zároveň se uloží do konfigurace integrace (přežije restart).

### Úpravy a korekce (Adjustments)
Všechny posuny se zadávají jako **kladná čísla ve °C** – směr (+ nebo −) určí systém automaticky podle toho, zda topí nebo chladí:
* **Levný / Drahý tarif posun:** O kolik °C se posune cíl při levném tarifu ke komfortu a při drahém k úsporám (`0` = vypnuto).
* **Vedro: maximum předpovědi / předchladit o:** Při očekávaném vedru nad práh sníží cíl chlazení o zadanou hodnotu.
* **Topení: oteplení / snížit cíl o:** Při očekávaném oteplení nad práh sníží cíl topení.
* **Topení: jasno/polojasno při oblačnosti do (%):** Maximální procento oblačnosti (výchozí `40 %`), které se považuje za slunečné počasí.
* **Topení: snížit cíl při slunečním svitu o (°C):** O kolik °C se sníží cíl topení při slunečném počasí (výchozí `1.0 °C`).
* **Topení: minimální výška slunce nad obzorem (°):** Minimální elevace ze senzoru `sun.sun` (výchozí `10°`). Pod touto hranicí (v noci, za úsvitu/soumraku) se sluneční korekce neuplatňuje.
* **Nikdo doma: posun k úsporám:** Posun cíle při nepřítomnosti osob (výchozí `2.0 °C`).

### Sezóna (Season)
* **Režim sezóny:** `Automaticky`, `Podle měsíců v kalendáři`, `Vždy chlazení`, `Vždy topení`, `Vypnuto`.
* **Měsíce chlazení / topení:** Použijí se pouze v kalendářním režimu.
* **Auto prahy, hystereze a minimum hodin:** Parametry pro automatické přepínání popsané v [kapitole 5](#5-automatické-určování-sezóny).

### Noční režim (Night mode)
* **Zapnout noční režim:** Hlavní vypínač globálního nočního režimu.
* **Plán noci (`night_schedule_entity`):** Volitelný `schedule` nebo `binary_sensor`. Pokud je nastaven, má přednost před pevným časem níže (`on` = noc).
* **Noc začíná v / končí v:** Časové okno (může přecházet přes půlnoc, např. `22:00` → `06:00`).
* **Topení / Chlazení noční posun:** O kolik se v noci sníží topení / zvýší chlazení.
* **V noci ignorovat tarif:** Zabrání tomu, aby noční levný tarif zbytečně přetápěl ložnici.
* **Noc: vypnout jednotku místo pouhého snížení cíle (`night_off_enabled`):** Pokud je v místnosti dostatečně teplo/chladno, jednotka se v noci úplně vypne (`off`) a znovu se zapne až při poklesu/nárůstu na **noční záložní teplotu** (s hysterezí danou **odstupem pro vypnutí**).

### Kotel (Boiler)
Slouží pro systémy, kde ohřev TUV sdílí stejné venkovní tepelné čerpadlo s klimatizací:
* **Kotel sdílí tepelné čerpadlo:** Aktivuje blokování chlazení během ohřevu vody.
* **Chlazení blokováno od / do:** Denní časové okno ohřevu TUV.
* **Entita požadavku kotle:** Senzor, který blokuje chlazení kdykoli je `on` (bez ohledu na čas).
* **Akce jednotky při blokaci:** `Vypnout` nebo `Jen ventilátor`.

### API rozpočet (API budget)
* **Denní limit požadavků:** Výchozí `200`.
* **Rezerva pro bezpečnostní akce (%):** Procento limitu (výchozí `15 %`), které se nikdy nevyčerpá na běžný komfort, aby vždy prošlo vypnutí při otevření okna nebo konfliktu s kotlem.
* **Předpokládaný počet požadavků na zápis:** Výchozí `1.0` (změna režimu + teploty najednou se automaticky počítá jako `2.0`).
* **Režim ECO / MINIMAL pod (zápisů/h):** Prahy pro přechod do úsporných režimů komunikace.
* **Minimum minut mezi zápisy na jednotku:** Ochrana proti častému přenastavování jedné jednotky (výchozí `10 min`).
* **Sekundy mezi libovolnými dvěma zápisy:** Rozestup fronty požadavků (výchozí `3 s`).

### Chování a ochrany (Behaviour)
* **Zpoždění po otevření / zavření okna:** Jak dlouho musí být okno otevřené, než se jednotka vypne (výchozí `2 min`), a jak dlouho po zavření čeká na obnovení provozu.
* **Hystereze zápisu cílové teploty:** Minimální rozdíl mezi aktuální teplotou na jednotce a novým výpočtem, aby se odeslal příkaz (výchozí `0.5 °C`).
* **Podržení po ruční změně:** Pokud někdo změní teplotu nebo režim fyzickým ovladačem či v aplikaci Daikin, **Climate Cerberos** tuto místnost po zadanou dobu (`60 min`) neovládá (`hold`).
* **Doba ustálení po zápisu:** Čas po odeslání příkazu z HA (`10 min`), během kterého se změny stavu na jednotce nepovažují za ruční zásah uživatele (kvůli zpoždění cloudu).
* **Ochrana čerpadla (Pump Guard):** Minimální doba běhu čerpadla po klidu (`min_pump_on_minutes` / `pump_idle_before_run_minutes`) a minimální doba vypnutí (`min_pump_off_minutes`).

### Nastavení místnosti (Room settings)
* **Klimatizační entita Daikin:** Cílová entita `climate.*` z integrace Daikin Onecta.
* **Externí teploměr:** Senzor skutečné teploty v dané místnosti.
* **Výběr plánu Daikin (`schedule_entity`):** Entita `select.*` pro přepnutí na interní týdenní plán jednotky při vyčerpání API limitu (zvlášť pro topení a chlazení).
* **Čidla oken / dveří:** Seznam binárních senzorů; otevření kteréhokoli z nich jednotku odstaví.
* **Senzory přítomnosti v místnosti:** Lokální čidla přítomnosti (přebíjejí globální přítomnost).
* **Offset při chlazení / topení:** Individuální teplotní korekce místnosti.
* **Výchozí odchylka čidla (`default_bias`):** Počáteční odhad rozdílu stropního čidla jednotky oproti místnosti (výchozí `0.5 °C`).
* **Minimální / Maximální cíl:** Bezpečnostní limity cílové teploty pro daný pokoj.
* **Vypnout pod / nad teplotou místnosti (`too_cold_off` / `too_hot_off`):** Tvrdý vypínací práh (s hysterezí `0.5 °C`), pokud je v místnosti už dostatečně chladno/teplo. Má přednost i před posunem z extra režimu.
* **Entity extra režimu a akce:** Např. spínač herního režimu nebo TV – může buď posunout cílovou teplotu o zadaný offset, nebo jednotku okamžitě vypnout.
* **Priorita režimů (`mode_priority`):** Volba vzájemné priority mezi extra režimem, nočním režimem a přítomností.
* **Noční režim této místnosti:** `Globální`, `Individuální` (otevře formulář s vlastními časy a teplotami pro tento pokoj), nebo `Žádný` (např. pro obývací pokoj).

---

## 7. Přehled všech vytvořených entit v Home Assistantu

### Hlavní zařízení (`Climate Cerberos`)
* **`switch.climate_cerberos_observe_only_dry_run`** *(Konfigurace)*: Přepínač režimu *Pouze sledovat (Dry Run)*.
* **`number.climate_cerberos_base_heat_comfort`** *(Konfigurace)*: Editovatelná základní komfortní teplota pro topení.
* **`number.climate_cerberos_base_cool_comfort`** *(Konfigurace)*: Editovatelná základní komfortní teplota pro chlazení.
* **`sensor.climate_cerberos_season`**: Aktivní sezóna (`heat`, `cool`, `off`).
* **`sensor.climate_cerberos_budget_mode`** *(Diagnostika)*: Režim rozpočtu API (`normal`, `eco`, `minimal`, `fallback`).
* **`sensor.climate_cerberos_budget_remaining`** *(Diagnostika)*: Zbývající denní požadavky API.
* **`sensor.climate_cerberos_budget_spendable`** *(Diagnostika)*: Využitelný počet požadavků po odečtení rezervy a pollingu.
* **`sensor.climate_cerberos_polling_per_hour`** *(Diagnostika)*: Odhadovaná spotřeba pollingu za hodinu.
* **`sensor.climate_cerberos_hours_to_reset`** *(Diagnostika)*: Počet hodin do dalšího denního resetu limitu.
* **`sensor.climate_cerberos_outlook_avg_4h` / `12h` / `24h` / `max_12h` / `min_12h` / `sunny_hours_4h`**: Odvozené metriky z hodinové předpovědi počasí.

### Zařízení pro každou místnost (`Smart <Místnost>`)
* **`climate.smart_<mistnost>`**: Virtuální termostat místnosti (režimy `AUTO` / `OFF`, profily `comfort` / `eco` / `boost`, změna teploty upravuje `manual_shift` s krokem `0.5 °C`).
* **`button.smart_<mistnost>_reset_manual_offset`** *(Konfigurace)*: Tlačítko pro okamžité vynulování ručního posunu teploty (`manual_shift = 0.0`) a zrušení ručního podržení (`hold`).
* **`sensor.smart_<mistnost>_learning_diagnostics`** *(Diagnostika)*: Průměrná 1hodinová chyba predikce modelu (`rolling_mae_1h` ve °C) s atributy `beta_heat`, `beta_cool`, `gain_heat`, `bandwidth_heat`, `cooling_k`, `solar_s`, `confidence_heat`, `ready_for_control`, `last_prediction_1h` a `room_temp_deviation`.

---

## 8. Přepínač „Pouze sledovat“ (Dry Run)

Na zařízení **Climate Cerberos** v Home Assistantovi naleznete přepínač **`Observe only (dry run)`**, který je po první instalaci **ve výchozím stavu ZAPNUTÝ**:
* **Zapnuto (`ON`):** Integrace provádí veškeré výpočty, sleduje rozpočet i počasí a výsledek zapisuje do atributů entity `climate.smart_<mistnost>` (`would_do`, `unit_setpoint`, `bias`, `reasons`) i do logu, ale **neodesílá žádné příkazy do fyzických jednotek**. Ideální pro bezpečné ověření chování po instalaci.
* **Vypnuto (`OFF`):** **Climate Cerberos** plně přebírá řízení a odesílá změny do jednotek Daikin.
