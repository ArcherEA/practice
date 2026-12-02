"""Mark unpaid checkouts as expired and release their stock holds.

Run from `backend/`:  uv run python -m app.scripts.expire_orders
Stripe normally sends `checkout.session.expired` itself; this is the safety net for a missed
webhook (holds also stop counting on their own when they run out). There is no scheduler; run
it by hand or from any cron (see docs/DATABASE.md).
"""

import logging

from sqlmodel import Session

from app.core.db import engine
from app.modules.commerce.orders import expire_stale_orders

logger = logging.getLogger(__name__)


def main() -> int:
    with Session(engine) as session:
        expired = expire_stale_orders(session)
    logger.info("Expired %d stale pending order(s)", expired)
    return expired


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
