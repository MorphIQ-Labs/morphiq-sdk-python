"""Inspect the calling key's account once. Requires MORPHIQ_API_KEY."""

from morphiq_sdk import MorphIQ, RateLimitError


def main() -> None:
    with MorphIQ() as client:
        try:
            response = client.account.get()
        except RateLimitError as error:
            delay = error.retry_delay()
            if delay is None:
                raise SystemExit("Account read limit reached. Try again later.") from None
            raise SystemExit(f"Account read limit reached. Wait {delay:g} seconds.") from None

    account = response.account
    usage = account.usage
    print("Account status", account.status, "as of", account.as_of)
    if account.policy is not None:
        print("Plan", account.policy.plan, "limit scope", account.policy.limit_scope)
    if account.budget is not None:
        print("Scheduled allowance (CU)", account.budget.allowance_cu, account.budget.period)
    print("Unallocated balance (CU)", usage.unallocated_balance_cu)
    print("Outstanding grants (CU)", usage.outstanding_grants_cu)
    print("Lifetime settled usage (CU)", usage.settled_cu_all_time)
    print("Lifetime credits (CU)", usage.credited_cu_all_time)
    if usage.provisional:
        print("Settlement is still in progress.")
    charged = response.metadata.charged_cu
    print("CU charged for this read", charged if charged is not None else "not reported")


if __name__ == "__main__":
    main()
