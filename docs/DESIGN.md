# Design system (`DESIGN.md`)

The site is judged against the Awwwards bar (Design 40%, Usability 30%, Creativity 20%,
Content 10%), but it is built for one job: **search any product and see, in one glance, which
store sells it, for how much, and where the sale is real.**

## 1. Brief

- **Subject:** SaleRadar, a Pakistani price comparison site whose promise is price truth.
- **Audience:** shoppers on budget Android phones and slow 4G, in English and Urdu.
- **Job:** answer "kahan sab se sasta hai, aur kahan sale lagi hui hai?" in under 3 seconds.
- **Constraints:** server-rendered Jinja + FastAPI (no build step), first paint fast on a
  mid-range phone, RTL Urdu, admin and merchant pages share the same stylesheet.

## 2. Concept card

```
Idea:        Every product is a row on a bazaar rate board: each store's rate side by side,
             the cheapest one circled, and fake "was" prices struck off in red.
Metaphor:    The rate list board of a Pakistani market (the mandi/electronics-market board that
             shows today's rate per shop), kept honest like a shopkeeper's khata.
Signature:   On search results the rates tick into place store by store, the cheapest is
             circled in green, and an inflated "was" price gets a hand-drawn red strike with
             the note "fake sale".
Emotion:     Relief and clarity: "now I know where to buy".
Motion verb: tick and strike. Numbers roll up into their slot like a rate board; marks draw
             on like a pen on the board.
Screenshot:  The results board for one product: six store rows, a green circle round the
             lowest rate, one struck-through "was" price.
```

**Anchor:** SaleRadar's real differentiator is auditing "was" prices against 30-day history
and ranking every store by delivered price. A rate board with strikes cannot be moved to a
portfolio, a SaaS or a fashion brand: it only makes sense for a price-truth engine in a
market where every shop shows its own rate.

**Three concepts considered**

| Concept | Territory | Orig. | Fit | Feasible | Portability (low = good) |
|---|---|---|---|---|---|
| A. Rate board: rows of store rates, cheapest circled, fakes struck | place + material | 4 | 5 | 5 | 1 |
| B. Receipt tape: every result prints as a till receipt with the real total | material | 3 | 3 | 4 | 3 |
| C. Price radar sweep: a circular radar plots stores by price | name | 3 | 3 | 2 | 3 |

A wins: it is the most direct answer to the job (it *is* the comparison), and it keeps working
on a 390 px phone as stacked rows. C's radar was kept only as the logo mark.

## 3. Art direction

### Palette (one committed light theme; a designed dark theme follows the same roles)

| Role | Light | Dark | Source / use |
|---|---|---|---|
| `ground` | `#F1F2EE` | `#111410` | chalk white of a rate board |
| `ink` | `#121411` | `#ECEEE8` | board lettering, prices |
| `muted` | `#585D55` | `#A3A89F` | meta, timestamps (AA on ground) |
| `line` | `#D6D9D1` | `#2A2E28` | board rules |
| `rate` (accent) | `#D3261C` | `#FF6A5C` | sale red: the strike, "fake sale", live dot. Used rarely |
| `best` | `#0B7A47` | `#4FD38E` | the cheapest-rate circle and verified drops |
| `curtain` | `#121411` | `#ECEEE8` | header bar of the board, footer field |

Red and green carry meaning only (fake vs. cheapest/real). Nothing else is colored.

### Type

- **Board** (Big Shoulders Display, 600 to 900, self-hosted, 35 KB): prices, headings,
  wordmark. Condensed like painted market signage, so a long PKR price fits a phone column.
  Always `tabular-nums` for rates.
- **Text** (Host Grotesk, 400 to 700, self-hosted, 20 KB): all reading and UI text.
- Urdu falls back to the system's Noto Nastaliq Urdu.
- Scale: `--t-mega clamp(3.2rem, 1rem + 9vw, 9rem)`, `--t-xl clamp(2.2rem, 1.2rem + 3.6vw, 4.5rem)`,
  `--t-l clamp(1.6rem, 1.2rem + 1.4vw, 2.4rem)`, body 16 px / 1.5. Display tracking
  -0.01em (the face is already condensed), leading 0.9.

### Grid and rhythm

- 12 columns, gutter `clamp(16px, 2.5vw, 32px)`, max width 1320 px.
- The board column (rates) always starts on the same line as the page title, so the eye drops
  straight from "what" to "where and how much".
- Section moods: tight (board rows), normal (lists), airy (home statement), field (footer).

### Shape and detail

- One radius: 6 px on controls, 0 on board rows (boards are ruled, not carded).
- Hairline rules between rows like a ruled board; the header row of a board is the ink field.
- Focus ring: 3 px `best` outline, 2 px offset. Selection: `rate` on white.

## 4. Motion language

- **Tick:** a rate's digits roll up from below in their slot (`translateY(100%)` to 0, 480 ms,
  `cubic-bezier(.2,.8,.2,1)`), rows staggered 50 ms, in reading order.
- **Strike:** fake "was" prices get a red line drawn across (`clip-path` 0 to 100%, 520 ms) after
  the row has ticked in. The cheapest rate gets its green circle drawn (SVG stroke, 600 ms).
- **Primary hovers:** board rows slide their store arrow 6 px and fill the rate cell with ink
  (inversion). Buttons flood with ink from the bottom. Nav links draw an underline.
- **Continuity:** cross-document View Transitions (`@view-transition { navigation: auto }`) so
  the search field and page title morph between pages instead of hard-cutting.
- **Idle:** the "live" dot beside the store count pulses slowly. The board itself stays still
  at rest on purpose: rates must read as stable facts, so the motion is spent on arrival
  (tick, strike) and on feedback, not on decoration.
- **Reduced motion:** everything renders in its end state; strikes and circles are drawn, no
  movement.
- **Stack decision:** no GSAP/Lenis. The motion is a handful of CSS transitions triggered by
  one small IntersectionObserver script (< 2 KB), because the audience is on budget phones and
  the site has no other JS. Native scroll is kept.

## 5. Composition per page

```
HOME
[wordmark ··· search ··· nav]                       sticky ink bar
Kya khareedna hai?            <- t-mega statement, left on col 1
[ big search field ................ ] [Rate dekho]
16 stores · 54 products · rates checked 2 h ago      <- real counts
--------------------------------------------------
TODAY'S BOARD (3 products x 4 store rates, cheapest circled, fake struck)
--------------------------------------------------
Categories as an index list (group | items)          <- index list family
Tools: bank cards / installments / PTA / advisor     <- asymmetric pair
Footer field: big wordmark, links, disclaimer

SEARCH RESULTS
"iphone 15"  — 12 results · sorted by lowest rate
[filters]  | ROW: image | title + variant | store rates board (6 stores, best circled,
           |      sale %, struck fakes) | "Compare all N stores ->"

PRODUCT
Title + variant picker | lowest rate + truth score | offers as the full rate board
```

Phone (390 px): the board row stacks: image + title on top, then rates as a 2-column grid
of store/rate pairs, cheapest first; filters sit in a drawer.

## 6. Genericness test

- "A generic model would make a blue gradient hero with a search bar and four feature cards."
  Changed: no gradient, no feature cards; the hero is a plain-language question at poster size
  with the live board under it.
- "It would show product cards with one lowest price." Changed: results are rate boards that
  show every store's price and sale, which is the job.
- Emoji icons in the nav were removed; labels carry the information.

## 7. Accessibility and performance targets

- AA contrast in both themes, visible focus everywhere, skip link first, one `<h1>` per page.
- Fonts: 2 woff2 files, 55 KB total, `font-display: swap`, both preloaded.
- JS: one inline-free script, no framework. LCP is the hero text.
