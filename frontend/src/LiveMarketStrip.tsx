
import { useEffect, useState } from "react";
import AtmOiSummary from "./AtmOiSummary";
import { apiUrl } from "./config/api";

interface MarketCardData {
  id: string;
  name: string;
  price: number | null;
  change?: number | null;
  change_pct?: number | null;
  status: string;
  currency?: string | null;
  source?: string;
  symbol?: string;
  error?: string;
  quote_time?: number | null;
  received_at?: number;
  history: { time: number; value: number }[];
}

interface MarketOverview {
  cards: MarketCardData[];
  global_cards?: MarketCardData[];
  fetched_at: string;
  source?: string;
  atm: {
    strike: number | null;
    spot: number | null;
    status: string;
    spot_change_pct: number | null;
    quote_time: number | null;
  };
}

interface MarketDefinition {
  id: string;
  name: string;
  aliases?: string[];
  selectable?: boolean;
  category?: string;
}

interface LiveMarketStripProps {
  symbol?: string;
  expiry?: string;
  onMarketChange?: (symbol: string) => void;
}

// ---------------------------------------------------------
// INDIAN MARKETS
// ---------------------------------------------------------

const INDIAN_MARKETS: MarketDefinition[] = [
  { id: "NIFTY", name: "NIFTY 50", selectable: true },
  { id: "BANKNIFTY", name: "BANK NIFTY", selectable: true },
  { id: "FINNIFTY", name: "FINNIFTY", selectable: true },
  { id: "MIDCPNIFTY", name: "MIDCPNIFTY", selectable: true },
  { id: "NIFTYNXT50", name: "NIFTY NEXT 50", selectable: true },
  { id: "SENSEX", name: "SENSEX", selectable: true },
  { id: "BANKEX", name: "BANKEX", selectable: true },
  {
    id: "CRUDE",
    name: "CRUDE OIL",
    aliases: ["MCXCRUDE", "CRUDEOIL"],
  },
];

// ---------------------------------------------------------
// GLOBAL INDICES
// ---------------------------------------------------------

const GLOBAL_INDICES: MarketDefinition[] = [
  {
    id: "DOWJONES",
    name: "DOW JONES (DJIA)",
    aliases: ["GLOBALDJIA", "DJIA", "DOW"],
  },
  {
    id: "NASDAQ100",
    name: "NASDAQ 100",
    aliases: ["GLOBALNASDAQ100", "NDX", "NASDAQ"],
  },
  {
    id: "SP500",
    name: "S&P 500",
    aliases: ["GLOBALSP500", "SPX", "SP500INDEX"],
  },
  {
    id: "NIKKEI225",
    name: "NIKKEI 225",
    aliases: ["GLOBALNIKKEI", "NIKKEI"],
  },
  {
    id: "HANGSENG",
    name: "HANG SENG",
    aliases: ["GLOBALHANGSENG", "HSI"],
  },
  {
    id: "SHANGHAI",
    name: "SHANGHAI COMPOSITE",
    aliases: ["GLOBALSHANGHAI", "SSEC", "SHANGHAICOMPOSITE"],
  },
  {
    id: "KOSPI",
    name: "KOSPI",
    aliases: ["GLOBALKOSPI"],
  },
  {
    id: "STI",
    name: "STRAITS TIMES (STI)",
    aliases: ["GLOBALSTI", "STRAITSTIMES"],
  },
  {
    id: "TAIEX",
    name: "TAIEX",
    aliases: ["GLOBALTAIEX"],
  },
  {
    id: "ASX200",
    name: "ASX 200",
    aliases: ["GLOBALASX200", "ASX"],
  },
  {
    id: "FTSE100",
    name: "FTSE 100",
    aliases: ["GLOBALFTSE", "FTSE"],
  },
  {
    id: "DAX",
    name: "DAX",
    aliases: ["GLOBALDAX", "GER40"],
  },
  {
    id: "CAC40",
    name: "CAC 40",
    aliases: ["GLOBALCAC40", "CAC"],
  },
  {
    id: "EUROSTOXX50",
    name: "EURO STOXX 50",
    aliases: ["GLOBALEUROSTOXX50", "STOXX50", "SX5E"],
  },
];

// ---------------------------------------------------------
// GLOBAL INDICATORS
// ---------------------------------------------------------

const GLOBAL_INDICATORS: MarketDefinition[] = [
  {
    id: "GIFTNIFTY",
    name: "GIFT NIFTY",
    aliases: ["GLOBALGIFTNIFTY", "GIFTSNIFTY", "SGXNIFTY"],
  },
  {
    id: "DXY",
    name: "US DOLLAR INDEX",
    aliases: ["GLOBALDXY", "USDX", "DOLLARINDEX"],
  },
  {
    id: "USDINR",
    name: "USD/INR",
    aliases: ["GLOBALUSDINR", "USDINRSPOT"],
  },
  {
    id: "BRENTCRUDE",
    name: "BRENT CRUDE",
    aliases: ["GLOBALBRENT", "BRENT", "UKOIL"],
  },
  {
    id: "WTICRUDE",
    name: "WTI CRUDE",
    aliases: ["GLOBALWTI", "WTI", "USOIL"],
  },
  {
    id: "GOLD",
    name: "GOLD",
    aliases: ["GLOBALGOLD", "GOLDSPOT", "XAUUSD"],
  },
  {
    id: "SILVER",
    name: "SILVER",
    aliases: ["GLOBALSILVER", "SILVERSPOT", "XAGUSD"],
  },
  {
    id: "US10Y",
    name: "US 10Y YIELD",
    aliases: ["GLOBALUS10Y", "US10YEAR", "TNX", "US10YIELD"],
  },
  {
    id: "USVIX",
    name: "US VIX",
    aliases: ["GLOBALUSVIX", "VIX", "CBOEVIX"],
  },
  {
    id: "INDIAVIX",
    name: "INDIA VIX",
    aliases: ["GLOBALINDIAVIX", "INDIAVOLATILITY"],
  },
  {
    id: "FIIDII",
    name: "FII / DII",
    aliases: ["GLOBALFIIDII", "FIIDATA", "DII", "FIIDIIDATA"],
  },
];

// ---------------------------------------------------------
// GLOBAL FUTURES
// ---------------------------------------------------------

const GLOBAL_FUTURES: MarketDefinition[] = [
  {
    id: "DOWFUTURES",
    name: "DOW FUTURES",
    aliases: ["GLOBALDOWFUTURES", "YM", "DJIFUTURES"],
  },
  {
    id: "NASDAQFUTURES",
    name: "NASDAQ FUTURES",
    aliases: ["GLOBALNASDAQFUTURES", "NQ", "NASDAQ100FUTURES"],
  },
  {
    id: "SP500FUTURES",
    name: "S&P 500 FUTURES",
    aliases: ["GLOBALSP500FUTURES", "ES", "SPXFUTURES"],
  },
];

// ---------------------------------------------------------
// COMPLETE MARKET LIST
// ---------------------------------------------------------

const MARKET_LIST: MarketDefinition[] = [
  ...INDIAN_MARKETS,
  ...GLOBAL_INDICES,
  ...GLOBAL_INDICATORS,
  ...GLOBAL_FUTURES,
];

// ---------------------------------------------------------
// HELPERS
// ---------------------------------------------------------

const signed = (n: number) =>
  `${n >= 0 ? "+" : ""}${n.toFixed(2)}`;

const normalizeSymbol = (value?: string) =>
  (value || "")
    .toUpperCase()
    .replace(/[^A-Z0-9]/g, "");

const CURRENCY_SYMBOLS: Record<string, string> = {
  INR: "₹",
  USD: "$",
  EUR: "€",
  GBP: "£",
  JPY: "¥",
  HKD: "HK$",
  CNY: "¥",
  KRW: "₩",
  SGD: "S$",
  TWD: "NT$",
  AUD: "A$",
};

const formatted = (card: MarketCardData) => {
  if (
    card.price == null ||
    !Number.isFinite(card.price)
  ) {
    return "—";
  }

  const currency = card.currency
    ? CURRENCY_SYMBOLS[card.currency.toUpperCase()] || ""
    : "";

  return `${currency}${card.price.toLocaleString("en-IN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
};

// ---------------------------------------------------------
// MERGE API DATA
// ---------------------------------------------------------

function mergeApiCards(
  result: MarketOverview
): MarketCardData[] {
  const combined = [
    ...(Array.isArray(result.cards) ? result.cards : []),
    ...(Array.isArray(result.global_cards)
      ? result.global_cards
      : []),
  ];

  const unique = new Map<string, MarketCardData>();

  for (const card of combined) {
    if (!card || typeof card !== "object") {
      continue;
    }

    const key =
      normalizeSymbol(card.id) ||
      normalizeSymbol(card.symbol) ||
      normalizeSymbol(card.name);

    if (!key) {
      continue;
    }

    const existing = unique.get(key);

    // Prefer the entry containing an actual price.
    if (
      !existing ||
      (existing.price == null && card.price != null)
    ) {
      unique.set(key, {
        ...card,
        history: Array.isArray(card.history)
          ? card.history
          : [],
      });
    }
  }

  return Array.from(unique.values());
}

// ---------------------------------------------------------
// MATCH API CARD WITH FRONTEND MARKET
// ---------------------------------------------------------

function findApiCard(
  market: MarketDefinition,
  apiCards: MarketCardData[]
): MarketCardData | undefined {
  const identifiers = [
    market.id,
    market.name,
    ...(market.aliases || []),
  ].map(normalizeSymbol);

  return apiCards.find((card) => {
    const cardIdentifiers = [
      card.id,
      card.symbol,
      card.name,
    ].map(normalizeSymbol);

    return cardIdentifiers.some(
      (value) =>
        value && identifiers.includes(value)
    );
  });
}

// ---------------------------------------------------------
// LIVE MARKET STRIP
// ---------------------------------------------------------

export default function LiveMarketStrip({
  symbol = "NIFTY",
  expiry = "",
  onMarketChange,
}: LiveMarketStripProps) {
  const [data, setData] =
    useState<MarketOverview | null>(null);

  const [apiCards, setApiCards] =
    useState<MarketCardData[]>([]);

  const [error, setError] = useState("");
  const [now, setNow] = useState(Date.now());

  // -------------------------------------------------------
  // FETCH LIVE MARKET DATA
  // -------------------------------------------------------

  useEffect(() => {
    let active = true;

    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;

    const load = async () => {
      const current = new AbortController();
      controller = current;

      const timeout = setTimeout(
        () => current.abort(),
        60000
      );

      try {
        const response = await fetch(
          apiUrl("/api/market/overview"),
          {
            signal: current.signal,
            cache: "no-store",
          }
        );

        const result = await response.json();

        if (!response.ok) {
          throw new Error(
            typeof result.detail === "string"
              ? result.detail
              : `Market API error ${response.status}`
          );
        }

        if (
          !Array.isArray(result.cards) ||
          !result.atm
        ) {
          throw new Error(
            "Invalid market overview response"
          );
        }

        const overview = result as MarketOverview;

        const mergedCards = mergeApiCards(overview);

        if (active) {
          setData(overview);
          setApiCards(mergedCards);
          setError("");
        }
      } catch (e) {
        if (active) {
          setError(
            e instanceof Error &&
              e.name === "AbortError"
              ? "Market quote request timed out"
              : e instanceof Error
                ? e.message
                : "Market quotes unavailable"
          );
        }
      } finally {
        clearTimeout(timeout);

        if (active) {
          timer = setTimeout(load, 5000);
        }
      }
    };

    void load();

    return () => {
      active = false;

      clearTimeout(timer);
      controller?.abort();
    };
  }, []);

  // -------------------------------------------------------
  // UPDATE STALE STATUS
  // -------------------------------------------------------

  useEffect(() => {
    const timer = setInterval(
      () => setNow(Date.now()),
      1000
    );

    return () => clearInterval(timer);
  }, []);

  const received = Date.parse(
    data?.fetched_at || ""
  );

  const requestStale =
    !!error ||
    (!!data &&
      (!Number.isFinite(received) ||
        now - received > 45000));

  // -------------------------------------------------------
  // BUILD ALL MARKET CARDS
  // -------------------------------------------------------

  const cards: MarketCardData[] = MARKET_LIST.map(
    (market) => {
      const apiCard = findApiCard(
        market,
        apiCards
      );

      if (apiCard) {
        return {
          ...apiCard,
          id: market.id,
          name: market.name,
          history: apiCard.history || [],
        };
      }

      return {
        ...market,
        price: null,
        change: null,
        change_pct: null,
        currency: null,
        status: data ? "unavailable" : "loading",
        history: [],
        error: data
          ? "Backend has not supplied this market quote."
          : undefined,
      };
    }
  );

  // -------------------------------------------------------
  // SELECTED MARKET
  // -------------------------------------------------------

  const selectedMarketCard = cards.find(
    (card) =>
      normalizeSymbol(card.id) ===
      normalizeSymbol(symbol)
  );

  const selectedSpotChange =
    selectedMarketCard?.change_pct ??
    (symbol === "NIFTY"
      ? data?.atm?.spot_change_pct
      : null);

  // -------------------------------------------------------
  // RENDER
  // -------------------------------------------------------

  return (
    <section
      className="market-strip"
      aria-label="Live global and Indian market overview"
      data-market-count={cards.length}
    >
      {cards.map((card) => {
        const stale =
          requestStale ||
          card.status === "stale" ||
          (card.quote_time != null &&
            now / 1000 - card.quote_time > 90);

        const unavailable = card.price == null;

        const down =
          card.change != null &&
          card.change < 0;

        const status = unavailable
          ? error
            ? "UNAVAILABLE"
            : card.status === "loading"
              ? "LOADING"
              : "UNAVAILABLE"
          : stale
            ? "STALE"
            : card.status === "delayed"
              ? "DELAYED"
              : "";

        const title =
          error ||
          card.error ||
          `${card.source || "Market data"}${card.symbol ? ` · ${card.symbol}` : ""
          }${card.quote_time
            ? ` · Provider time ${new Date(
              card.quote_time * 1000
            ).toLocaleString("en-IN", {
              timeZone: "Asia/Kolkata",
            })} IST`
            : ""
          }`;

        const isSelected =
          normalizeSymbol(symbol) ===
          normalizeSymbol(card.id);

        const selectable =
          Boolean(card.id) &&
          Boolean(onMarketChange) &&
          Boolean(
            MARKET_LIST.find(
              (market) =>
                market.id === card.id &&
                market.selectable
            )
          );

        return (
          <div
            className="market-card"
            key={card.id}
            title={title}
            role={selectable ? "button" : undefined}
            tabIndex={selectable ? 0 : undefined}
            aria-pressed={
              selectable ? isSelected : undefined
            }
            onClick={() => {
              if (selectable) {
                onMarketChange?.(card.id);
              }
            }}
            onKeyDown={(e) => {
              if (
                selectable &&
                (e.key === "Enter" || e.key === " ")
              ) {
                e.preventDefault();
                onMarketChange?.(card.id);
              }
            }}
          >
            <div className="market-card-content">
              <div className="muted tiny">
                {card.name}

                {status && (
                  <span className="amber">
                    {" "}· {status}
                  </span>
                )}
              </div>

              <strong className="market-value">
                {formatted(card)}
              </strong>

              <div
                className={
                  card.change == null ||
                    card.change === 0
                    ? "muted change"
                    : down
                      ? "negative change"
                      : "positive change"
                }
              >
                {card.change != null
                  ? `${signed(card.change)}${card.change_pct != null
                    ? ` (${signed(card.change_pct)}%)`
                    : ""
                  }`
                  : unavailable
                    ? "—"
                    : "Previous close unavailable"}
              </div>
            </div>
          </div>
        );
      })}

      {/* ATM remains the final box. */}
      <AtmOiSummary
        symbol={symbol}
        expiry={expiry}
        spotChange={selectedSpotChange}
      />
    </section>
  );
}
