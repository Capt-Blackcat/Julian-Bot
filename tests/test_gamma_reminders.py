from eventops.notifications import subscription_allows


def test_late_subscription_and_reschedule():
    joined = 1000000
    start = joined + 6 * 3600
    assert not subscription_allows(start, 1440, joined)
    assert not subscription_allows(start, 180, joined)
    assert subscription_allows(start, 120, joined)
    assert not subscription_allows(start, 120, start - 60)
    assert subscription_allows(start + 2 * 86400, 1440, joined)
    assert subscription_allows(start, 0, joined)
    assert subscription_allows(start, 1440, None)
