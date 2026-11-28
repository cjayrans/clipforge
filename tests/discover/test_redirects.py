"""Review B4: the directory client never follows a redirect off contentrewards.com."""

from __future__ import annotations

import httpx
import pytest
import respx

from clipforge.discover.directory import DirectoryClient, DirectoryError


@respx.mock(assert_all_called=False)
def test_a_redirect_to_whop_is_refused(respx_mock: respx.MockRouter) -> None:
    respx_mock.get("https://contentrewards.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-Agent: *\nAllow: /")
    )
    respx_mock.get("https://contentrewards.com/c/campaigns/x").mock(
        return_value=httpx.Response(302, headers={"location": "https://whop.com/experiences/exp_x"})
    )
    whop = respx_mock.get("https://whop.com/experiences/exp_x").mock(return_value=httpx.Response(200, text="whop"))
    client = DirectoryClient(sleep=lambda _s: None, backoff_s=0)
    with pytest.raises(DirectoryError, match="contentrewards.com only"):
        client.get("https://contentrewards.com/c/campaigns/x")
    assert not whop.called
