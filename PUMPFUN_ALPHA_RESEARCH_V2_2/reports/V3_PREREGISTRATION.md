# Bot V3: pre-rejestracja porównania (zapisana przed startem symulacji, 2.12.2026)

Cel: nie wybierać „najlepszego wariantu” z wielu porównań na małej próbie. Przy 7 wariantach i ~10–30 transakcjach któryś
zawsze wyjdzie dobrze przez przypadek.

## Porównanie pierwotne (jedno)

- **H0:** wyjście przed zrzutem (wyzwalacze T1/T2/T3) nie poprawia wyniku.
- **Warianty:** `BR` (wejście B: 30–45 s po migracji z potwierdzeniem; wyjście +50% albo 2 min; z wyjściem przed zrzutem)
  i `BR0` (to samo **bez** wyjścia przed zrzutem). Obie dostają te same sygnały, więc to porównanie sparowane.
- **Monety:** pump.fun i inne launchpady łącznie (wyniki osobno tylko jako opis).
- **Miara:** średni wynik realny na transakcję (USD, po opłatach) oraz różnica sparowana BR − BR0 na tych samych monetach.
- **Kryterium:** dolna granica 90% bootstrapu różnicy sparowanej > 0 na danych holdout.

## Podział danych

1. **Doba 1 (od startu usługi `v3sim` po wdrożeniu):** dane eksploracyjne. Wolno na nich ustawić progi
   (T3: liczba portfeli, okno, wiek portfela; filtry wejścia).
2. **Doba 2:** holdout, bez żadnych zmian parametrów. Rozstrzyga porównanie pierwotne.
3. Pozostałe warianty (A*, BM, BS) są **eksploracyjne**: nie są podstawą decyzji o handlu na żywo, dopóki nie przejdą
   tego samego testu na kolejnym holdoucie.

## Dane uzupełniające (kalibracja bez kosztu)

- `research/v3_shadow/*.jsonl`: każda sprawdzona kandydatka (także odrzucona) z cechami, decyzją i powodem, oraz koszt
  efektywny każdego wejścia (wpływ na cenę, natychmiastowa sprzedaż).
- `research/migrations/`: pełna taśma transakcji z portfelami każdej migracji, zapisywana godzinę po zdarzeniu.
  Wynik odrzuconych kandydatek liczy się z niej offline, więc filtry kalibrujemy także na odrzuconych.

## Stawka

- Stała $5 do 200 zamkniętych transakcji wariantu. Mniejszy ułamek kapitału (np. 0,5% z 1 SOL ≈ $0,36) zjadłyby stałe
  koszty sieci i napiwku, ok. 4–5% pozycji.
- Pół Kelly (maks. 2×) dopiero po 200 transakcjach i przy dolnej granicy średniej > 0.
