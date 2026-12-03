# Kształty przebiegu po migracji: pre-rejestracja (zapisana 3.12.2026 ok. 14:40 UTC, przed danymi z 3.12)

Cel: sprawdzić, czy da się przy migracji odróżnić monety, które przetrwają (przebieg jak QAL, PRUNCE, Overmas,
tardigrade), od pomp ze zrzutem i zwykłych spadków. Hipotezę i progi ustalono na eksploracyjnej paczce z 2.12
(84 migracje z ≥ 30 min taśmy, ok. 22:00–24:00 UTC). Na danych z 3.12 nie wolno ich zmieniać.

## Wynik eksploracyjny (2.12, ten sam skrypt — NIE rozstrzyga)

122 migracje z taśmą zapisaną ≥ 60 min po migracji (90 Meteora, 24 pump.fun, 8 Raydium); przetrwało 60 min: 5,
trwały wzrost: 0, pompa i zrzut: 42. Wolna migracja 3/16 (19%) vs szybka 2/67 (3%), p = 0,047 — progi dobrane
na tych danych, więc to tylko powód do testu na 3.12.

## Dane rozstrzygające

- Paczka `export/2026-12-03.tar.gz` (pierwsza pełna doba zapisu): `migrations/` (taśma do ok. 1 h po migracji)
  i `migrations_late/` (druga taśma do ok. 2,5 h), połączone po transakcji.
- Populacja: wszystkie migracje Solany z tej doby, których taśma została zapisana co najmniej 60 min po migracji
  (liczy się czas zapisu, nie ostatnia transakcja — martwe monety bez transakcji też należą do populacji).
- Cena transakcji: `px`, a gdy brak — `usd / liczba tokenów`.
- Cena odniesienia `p0`: mediana cen transakcji 30–90 s po migracji (wejście tuż po „tabletce”).

## Wyniki (definicje stałe)

- **Przetrwała:** cena ostatniej transakcji do 60 min po migracji ≥ `p0`.
- **Trwały wzrost (A):** w ciągu 120 min cena ≥ 2 × `p0`, przed tym dołek nie głębszy niż −35%, a cena na końcu okna
  (120 min albo koniec taśmy) ≥ 1,5 × `p0`.
- **Pompa i zrzut:** szczyt ≥ 2 × `p0`, cena na końcu okna ≤ 0,2 × `p0`.

## Hipoteza pierwotna (jedna)

- **H1:** monety z **wolną migracją** (≥ 30 min od startu monety do migracji) częściej przetrwały 60 min niż monety
  z **szybką migracją** (< 10 min).
- Test: dokładny test Fishera, jednostronny, **p < 0,05**. Raportowane też: udział A w obu grupach i grupa 10–30 min
  (tylko opisowo).

## Hipoteza pomocnicza (opisowa, bez decyzji)

- W pierwszych 120 s po migracji ≥ 100 różnych kupujących → częściej przetrwała (ten sam test, raport bez korekty,
  oznaczony jako pomocniczy).

## Czego nie robimy

- Nie zmieniamy progów (30 / 10 min, 100 kupujących, definicji wyników) po obejrzeniu danych z 3.12.
- Każda dodatkowa analiza na 3.12 jest oznaczona jako **eksploracyjna** i wymaga kolejnej doby (4.12) do potwierdzenia.
- Wynik nie jest podstawą do handlu na żywo — najwyżej do nowej strategii w symulacji.

## Uruchomienie

```
python tools/migration_shapes.py --day 2026-12-03
```

Skrypt pobiera paczkę z `https://pumpfun.agentlead.cloud/live/export/`, rozpakowuje ją do katalogu tymczasowego
i drukuje raport.
