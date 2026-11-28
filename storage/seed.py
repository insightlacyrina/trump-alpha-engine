"""Initial, qualitative supply-chain hypotheses for the policy graph."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Exposure:
    ticker: str
    label: str
    role: str
    kind: str = "Ticker"


@dataclass(frozen=True)
class Route:
    target_type: str
    target: str
    sector: str
    direction: str
    weight: float
    exposures: tuple[Exposure, ...]


@dataclass(frozen=True)
class Theme:
    name: str
    description: str
    terms: tuple[str, ...]
    routes: tuple[Route, ...]


THEMES = (
    Theme(
        "tariffs",
        "Tariffs and cross-border trade",
        (
            "tariff",
            "tariffs",
            "reciprocal trade",
            "trade deficit",
            "section 232",
            "section 301",
            "import duties",
            "import duty",
            "ieepa",
            "关税",
        ),
        (
            Route(
                "TariffCode",
                "HTSUS 72",
                "steel",
                "positive",
                0.75,
                (
                    Exposure("NUE", "Nucor", "domestic steel producer"),
                    Exposure("STLD", "Steel Dynamics", "domestic steel producer"),
                    Exposure("SLX", "VanEck Steel ETF", "steel equity basket", "ETF"),
                ),
            ),
            Route(
                "TariffCode",
                "HTSUS 87",
                "autos",
                "negative",
                0.70,
                (
                    Exposure("GM", "General Motors", "automaker with cross-border supply chain"),
                    Exposure("F", "Ford Motor", "automaker with cross-border supply chain"),
                ),
            ),
            Route(
                "Region",
                "US trading partners",
                "retail",
                "negative",
                0.60,
                (
                    Exposure("XRT", "SPDR S&P Retail ETF", "retail equity basket", "ETF"),
                    Exposure("WMT", "Walmart", "retailer with cross-border supply chain"),
                ),
            ),
        ),
    ),
    Theme(
        "oil_gas",
        "Oil and gas production and permitting",
        (
            "oil",
            "natural gas",
            "lng",
            "drilling",
            "oil and gas",
            "energy emergency",
            "fossil fuel",
            "石油",
            "天然气",
        ),
        (
            Route(
                "Regulator",
                "US Department of Energy",
                "oil and gas",
                "positive",
                0.65,
                (
                    Exposure("XLE", "Energy Select Sector SPDR Fund", "energy equity basket", "ETF"),
                    Exposure("XOM", "Exxon Mobil", "integrated oil and gas"),
                    Exposure("LNG", "Cheniere Energy", "LNG export terminals"),
                ),
            ),
        ),
    ),
    Theme(
        "defense",
        "Defense procurement and appropriations",
        (
            "defense spending",
            "military spending",
            "defense procurement",
            "defense contractors",
            "pentagon",
            "nato",
            "国防",
        ),
        (
            Route(
                "Regulator",
                "US Department of Defense",
                "defense",
                "positive",
                0.75,
                (
                    Exposure("ITA", "iShares U.S. Aerospace & Defense ETF", "defense equity basket", "ETF"),
                    Exposure("LMT", "Lockheed Martin", "defense prime contractor"),
                    Exposure("RTX", "RTX", "defense prime and component supplier"),
                ),
            ),
        ),
    ),
    Theme(
        "financial_deregulation",
        "Bank capital and consumer finance regulation",
        (
            "bank regulation",
            "banking regulation",
            "capital requirements",
            "stress test",
            "financial deregulation",
            "dodd-frank",
            "basel iii",
            "cfpb",
            "金融监管",
        ),
        (
            Route(
                "Regulator",
                "Federal Reserve",
                "banking",
                "positive",
                0.65,
                (
                    Exposure("XLF", "Financial Select Sector SPDR Fund", "financial equity basket", "ETF"),
                    Exposure("JPM", "JPMorgan Chase", "diversified bank"),
                    Exposure("KRE", "SPDR S&P Regional Banking ETF", "regional bank basket", "ETF"),
                ),
            ),
        ),
    ),
    Theme(
        "drug_pricing",
        "Prescription drug pricing and reimbursement",
        (
            "drug price",
            "drug prices",
            "drug pricing",
            "most favored nation",
            "medicare negotiation",
            "prescription drug",
            "药价",
        ),
        (
            Route(
                "Regulator",
                "Centers for Medicare and Medicaid Services",
                "pharmaceuticals",
                "negative",
                0.75,
                (
                    Exposure("XLV", "Health Care Select Sector SPDR Fund", "healthcare equity basket", "ETF"),
                    Exposure("PFE", "Pfizer", "branded prescription medicines"),
                    Exposure("MRK", "Merck & Co.", "branded prescription medicines"),
                ),
            ),
        ),
    ),
    Theme(
        "tech_antitrust",
        "Technology platforms and antitrust",
        (
            "antitrust",
            "competition enforcement",
            "big tech",
            "monopolization",
            "digital markets",
            "反垄断",
        ),
        (
            Route(
                "Regulator",
                "US Department of Justice",
                "technology platforms",
                "negative",
                0.65,
                (
                    Exposure("GOOGL", "Alphabet", "digital platform and advertising"),
                    Exposure("META", "Meta Platforms", "digital platform and advertising"),
                    Exposure("XLK", "Technology Select Sector SPDR Fund", "technology equity basket", "ETF"),
                ),
            ),
        ),
    ),
    Theme(
        "crypto",
        "Digital assets and stablecoin regulation",
        (
            "crypto",
            "cryptocurrency",
            "bitcoin",
            "digital assets",
            "stablecoin",
            "strategic bitcoin reserve",
            "加密资产",
        ),
        (
            Route(
                "Regulator",
                "US Securities and Exchange Commission",
                "digital assets",
                "positive",
                0.65,
                (
                    Exposure("COIN", "Coinbase", "digital asset trading and custody"),
                    Exposure("IBIT", "iShares Bitcoin Trust ETF", "spot bitcoin fund", "ETF"),
                    Exposure("MSTR", "Strategy", "bitcoin treasury company"),
                ),
            ),
        ),
    ),
    Theme(
        "semiconductors",
        "Semiconductor export controls and subsidies",
        (
            "export control",
            "export controls",
            "advanced computing chips",
            "semiconductors",
            "chips act",
            "先进芯片",
        ),
        (
            Route(
                "Regulator",
                "Bureau of Industry and Security",
                "semiconductors",
                "negative",
                0.65,
                (
                    Exposure("SMH", "VanEck Semiconductor ETF", "semiconductor equity basket", "ETF"),
                    Exposure("NVDA", "NVIDIA", "advanced computing chip supplier"),
                    Exposure("AMD", "Advanced Micro Devices", "advanced computing chip supplier"),
                ),
            ),
        ),
    ),
)
