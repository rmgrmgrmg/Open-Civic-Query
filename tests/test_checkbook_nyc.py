from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from opencivicquery.models import Completeness
from opencivicquery.sources.base import SourceQueryError
from opencivicquery.sources.checkbook_nyc import (
    CHECKBOOK_HOST,
    FISCAL_YEAR_WARNING,
    LATEST_VERSION_WARNING,
    MAX_RESPONSE_BYTES,
    NO_MATCH_WARNING,
    PAYEE_NAME_WARNING,
    PENDING_WARNING,
    PIN_SUFFIXES_TRIED,
    PIN_WARNING,
    SPENDING_FIELDS,
    SPENDING_NO_MATCH_WARNING,
    SPENDING_ORDER_WARNING,
    SPENDING_ROW_GRAIN,
    SPENDING_SUB_VENDOR_WARNING,
    SUB_VENDOR_WARNING,
    TIMEOUT_SECONDS,
    VENDOR_CODE_WARNING,
    VENDOR_NAME_SCAN_ROWS,
    VENDOR_NAME_WARNING,
    CheckbookNyc,
)
from opencivicquery.sources.http import LookupPacing

# Values trimmed from live answers on 2026-12-11.
PRIME = {
    "prime_contract_id": "CT185020221402086",
    "document_code": "CT1",
    "parent_contract_id": "-",
    "vendor_record_type": "Prime Vendor",
    "prime_vendor": "IPC RESILIENCY PARTNERS",
    "sub_vendor": "-",
    "prime_contracting_agency": "Department of Design and Construction",
    "prime_contract_purpose": "East Side Coastal Resiliency - Area 1, Manhattan",
    "prime_contract_original_amount": "1272221100.00",
    "prime_contract_current_amount": "1410699113.08",
    "prime_vendor_spent_to_date": "1073771395.86",
    "prime_contract_version": "130",
    "prime_contract_start_date": "2021-08-16",
    "prime_contract_end_date": "2027-11-25",
    "prime_contract_registration_date": "2021-08-16",
    "prime_contract_award_method": "COMPETITIVE BID",
    "prime_contract_type": "CONSTRUCTION",
    "prime_contract_industry": "Construction Services",
    "prime_contract_pin": "85022B8018KXLC068",
    "prime_contract_apt_pin": "8502021RC0001C",
    "prime_oca_number": "",
    "sub_contract_reference_id": "-",
    "sub_contract_original_amount": "0.00",
    "sub_contract_current_amount": "0.00",
    "sub_vendor_paid_to_date": "0.00",
    "sub_contract_status": "-",
}
SUB = PRIME | {
    "vendor_record_type": "Sub Vendor",
    "sub_vendor": "IC FIRESTOP LLC",
    "prime_contract_original_amount": "0.00",
    "prime_contract_current_amount": "0.00",
    "prime_contract_version": "1",
}
PENDING = {
    "contract_id": "CTR85020221402086",
    "document_code": "CT1",
    "parent_contract_id": "",
    "prime_vendor": "IPC RESILIENCY PARTNERS",
    "agency": "Department of Design and Construction",
    "purpose": "EAST SIDE COASTAL RESILIENCY - AREA 1, MANHATTAN",
    "original_amount": "1272221100.00",
    "current_amount": "1410699113.08",
    "version": "183",
    "original_modified": "Modified",
    "start_date": "2021-08-13",
    "end_date": "2026-08-13",
    "received_date": "2026-12-03",
    "award_method": "COMPETITIVE BID",
    "contract_type": "CONSTRUCTION",
    "industry": "Construction Services",
    "pin": "85022B8018KXLC068",
    "apt_pin": "8502021RC0001C",
    "oca_number": "",
}


# Values trimmed from live answers on 2026-12-14
# (Spending by contract ID CT105720258804024, and by agency 850 for fiscal year 2025).
CHECK = {
    "issue_date": "2024-12-18",
    "check_amount": "52662.50",
    "payee_name": "WINGGLEE LLC",
    "contract_id": "CT105720258804024",
    "agency": "Fire Department",
    "department": "EMERGENCY MEDICAL SERV-OTPS",
    "budget_code": "9217 (EMS OPERATIONS OTPS)",
    "expense_category": "MEDICAL,SURGICAL & LAB SUPPLY",
    "expense_category_code": "1070",
    "spending_category": "Contracts",
    "capital_project": "",
    "document_id": "20250258040-1-DSB-EFT",
    "fiscal_year": "2025",
    "contract_purpose": "Purchase of Mucosal Atomizers FIRE & EMS",
    "sub_vendor": "No",
    "associated_prime_vendor": "N/A",
    "sub_contract_reference_id": "",
}
SUB_PAYMENT = CHECK | {
    "issue_date": "2024-07-29",
    "check_amount": "1977406.02",
    "payee_name": "American Structural Works A Joint Venture Comprised of GCCOM",
    "contract_id": "CT185020221402086",
    "agency": "Department of Design and Construction",
    "budget_code": "",
    "expense_category": "N/A",
    "document_id": "N/A",
    "sub_vendor": "Yes",
    "associated_prime_vendor": "IPC RESILIENCY PARTNERS",
}


def answer(
    rows: list[dict[str, str]],
    count: int | None = None,
    rows_element: str = "contract_transactions",
) -> httpx.Response:
    def element(name: str, value: str) -> str:
        escaped = value.replace("&", "&amp;").replace("<", "&lt;")
        return f"<{name}>{escaped}</{name}>" if value else f"<{name}/>"

    transactions = "".join(
        "<transaction>" + "".join(element(k, v) for k, v in row.items()) + "</transaction>"
        for row in rows
    )
    body = (
        '<?xml version="1.0"?>\n<response><status><result>success</result></status>'
        "<request_criteria/><result_records>"
        f"<record_count>{len(rows) if count is None else count}</record_count>"
        f"<{rows_element}>{transactions}</{rows_element}>"
        "</result_records></response>"
    )
    return httpx.Response(200, content=body.encode(), headers={"content-type": "application/xml"})


def failure(description: str) -> httpx.Response:
    body = (
        '<?xml version="1.0"?>\n<response><status><result>failure</result><messages><message>'
        f"<code>1001</code><description>{description}</description></message></messages>"
        "</status><request_criteria/></response>"
    )
    return httpx.Response(200, content=body.encode())


class Clock:
    now = 0.0

    def read(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


def spending(rows: list[dict[str, str]], count: int | None = None) -> httpx.Response:
    return answer(rows, count, rows_element="spending_transactions")


def source_answering(
    response: httpx.Response | Exception | list[httpx.Response],
) -> tuple[CheckbookNyc, list]:
    """A source whose interface gives these answers; a list gives one answer per request."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if isinstance(response, list):
            return response[len(requests) - 1]
        if isinstance(response, Exception):
            raise response
        return response

    clock = Clock()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pacing = LookupPacing("Test Checkbook", clock=clock.read, sleep=clock.sleep)
    return CheckbookNyc(client=client, pacing=pacing), requests


@pytest.mark.asyncio
async def test_the_request_is_one_escaped_xml_post_to_the_fixed_path() -> None:
    source, requests = source_answering(answer([PRIME, SUB]))

    prepared = source.search_contracts(contract_id="ct185020221402086", limit=10)
    assert requests == []
    found = await prepared.run()

    [request] = requests
    assert prepared.host == CHECKBOOK_HOST
    assert request.method == "POST"
    assert str(request.url) == "https://www.checkbooknyc.com/api"
    assert request.headers["content-type"] == "application/xml"
    assert request.headers["user-agent"].startswith("OpenCivicQuery/")
    body = request.content.decode()
    assert body.startswith("<request><type_of_data>Contracts</type_of_data>")
    assert "<records_from>1</records_from><max_records>10</max_records>" in body
    assert "<name>contract_id</name><type>value</type><value>CT185020221402086</value>" in body
    assert "<name>status</name><type>value</type><value>registered</value>" in body
    assert "<column>year</column>" not in body
    assert found.result.query == body
    assert found.result.query_url is None
    assert found.result.completeness == Completeness.COMPLETE
    assert found.result.next_query_args is None
    assert [row["vendor_record_type"] for row in found.result.rows] == [
        "Prime Vendor",
        "Sub Vendor",
    ]
    assert found.result.rows[0]["prime_oca_number"] is None
    assert SUB_VENDOR_WARNING in found.warnings
    assert LATEST_VERSION_WARNING in found.warnings


@pytest.mark.asyncio
async def test_contract_id_keeps_only_exact_matches_of_the_prefix_search() -> None:
    other = PRIME | {"prime_contract_id": "CT1850202214020861"}
    source, _ = source_answering(answer([PRIME, other]))

    found = await source.search_contracts(contract_id="CT185020221402086").run()

    assert [row["prime_contract_id"] for row in found.result.rows] == ["CT185020221402086"]
    assert any("left out 1 rows whose ID only starts with it" in w for w in found.warnings)


@pytest.mark.asyncio
async def test_more_rows_mark_the_result_partial_with_the_next_offset() -> None:
    source, requests = source_answering(answer([PRIME, SUB], count=141))

    found = await source.search_contracts(contract_id="CT185020221402086", limit=2).run()

    assert found.result.completeness == Completeness.TRUNCATED
    assert found.result.next_query_args == {"offset": 2}
    assert found.warnings[0].startswith("Partial result: Checkbook counts 141 rows")
    assert "offset 2" in found.warnings[0]

    source, requests = source_answering(answer([SUB], count=141))
    found = await source.search_contracts(
        contract_id="CT185020221402086", limit=2, offset=2
    ).run()
    assert "<records_from>3</records_from>" in requests[0].content.decode()
    assert found.result.next_query_args == {"offset": 3}
    assert any(w.startswith("This page skips the first 2 rows") for w in found.warnings)


@pytest.mark.asyncio
async def test_vendor_name_keeps_whole_words_and_lists_the_names_it_kept() -> None:
    brandeis = PRIME | {"prime_contract_id": "CT1", "prime_vendor": "BRANDEIS UNIVERSITY"}
    liro = PRIME | {"prime_contract_id": "CT2", "prime_vendor": "LIRO ENGINEERS INC"}
    liro_sub = SUB | {"prime_contract_id": "CT3", "sub_vendor": "LiRO Program & Construction"}
    under_liro = SUB | {"prime_contract_id": "CT2", "prime_vendor": "LIRO ENGINEERS INC"}
    rows = [row | {"year": "2026"} for row in (brandeis, liro, liro_sub, SUB, under_liro)]
    source, requests = source_answering(answer(rows, count=1491))

    found = await source.search_contracts(
        agency_code="850", fiscal_year=2026, vendor_name="  liro ", limit=5
    ).run()

    body = requests[0].content.decode()
    assert "liro" not in body.lower()
    assert "<column>year</column>" in body
    assert [row["prime_contract_id"] for row in found.result.rows] == ["CT2", "CT3"]
    assert VENDOR_NAME_WARNING in found.warnings
    assert any("Left out 3 of the 5 rows checked" in w for w in found.warnings)
    assert "<max_records>2000</max_records>" in body
    [names] = [w for w in found.warnings if "distinct vendor" in w]
    assert "LIRO ENGINEERS INC; LiRO Program & Construction" in names
    assert "IPC RESILIENCY" not in names
    assert "and 2 of those passed the vendor name check" in found.warnings[0]
    assert found.result.completeness == Completeness.TRUNCATED
    assert FISCAL_YEAR_WARNING in found.warnings
    assert found.rules[0].startswith("Before you total or attribute amounts")


@pytest.mark.asyncio
async def test_vendor_code_warns_that_it_also_matches_subcontractors() -> None:
    source, requests = source_answering(answer([PRIME]))

    found = await source.search_contracts(vendor_code="0000631395").run()

    assert "<value>0000631395</value>" in requests[0].content.decode()
    assert VENDOR_CODE_WARNING in found.warnings
    assert any("1 distinct vendor name: IPC RESILIENCY PARTNERS" in w for w in found.warnings)


@pytest.mark.asyncio
async def test_pending_rows_use_their_own_fields_and_warning() -> None:
    source, requests = source_answering(answer([PENDING]))

    found = await source.search_contracts(status="pending", agency_code="850").run()

    body = requests[0].content.decode()
    assert "<column>original_modified</column>" in body
    assert "<column>prime_contract_id</column>" not in body
    assert found.result.rows[0]["original_modified"] == "Modified"
    assert found.result.dataset_id == "contracts/pending/expense"
    assert PENDING_WARNING in found.warnings
    assert SUB_VENDOR_WARNING not in found.warnings


@pytest.mark.asyncio
async def test_no_match_leads_the_warnings() -> None:
    source, _ = source_answering(answer([], count=0))

    found = await source.search_contracts(agency_code="850", fiscal_year=2017).run()

    assert found.warnings[0] == NO_MATCH_WARNING
    assert found.result.completeness == Completeness.COMPLETE


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"vendor_name": "LIRO"},
        {"agency_code": "85"},
        {"agency_code": "8 50"},
        {"agency_code": "850</value>"},
        {"contract_id": "CT1%"},
        {"contract_id": "CT1_8502"},
        {"contract_id": "CT1<x/>"},
        {"vendor_code": "0000631395&x"},
        {"vendor_code": "A" * 21},
        {"agency_code": "850", "vendor_name": "ab"},
        {"agency_code": "850", "vendor_name": "LI​RO"},
        {"agency_code": "850", "status": "active"},
        {"agency_code": "850", "category": "payroll"},
        {"agency_code": "850", "status": "pending", "fiscal_year": 2026},
        {"agency_code": "850", "fiscal_year": 26},
        {"agency_code": "850", "fiscal_year": True},
        {"agency_code": "850", "limit": 0},
        {"agency_code": "850", "limit": 201},
        {"agency_code": "850", "offset": -1},
    ],
)
def test_an_invalid_search_never_reaches_the_source(arguments: dict[str, Any]) -> None:
    source, requests = source_answering(answer([PRIME]))

    with pytest.raises(SourceQueryError) as error:
        source.search_contracts(**arguments)

    assert error.value.code == "INVALID_QUERY_ARGUMENT"
    assert requests == []


@pytest.mark.asyncio
async def test_the_source_reason_for_a_refusal_reaches_the_caller() -> None:
    source, _ = source_answering(
        failure("Invalid value 'active' is provided for 'status'.")
    )

    with pytest.raises(SourceQueryError) as error:
        await source.search_contracts(agency_code="850").run()

    assert error.value.code == "QUERY_REJECTED"
    assert "Invalid value 'active'" in error.value.public_message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "status"),
    [
        (
            httpx.Response(
                200,
                content=b'<html><head><title>Page</title>'
                b"</head><body></body></html>",
            ),
            None,
        ),
        (httpx.Response(503, content=b"busy"), 503),
        (httpx.Response(301, headers={"location": "https://example.org/"}), 301),
        (httpx.Response(200, content=b"\xff\xfe"), None),
        (httpx.Response(200, content=b"<?xml version='1.0'?><response><status>"), None),
        (
            httpx.Response(
                200,
                content=b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x "y">]><response/>',
            ),
            None,
        ),
        (httpx.Response(200, content=b'<?xml version="1.0"?><other/>'), None),
    ],
)
async def test_an_unusable_answer_is_reported_as_unavailable_once(
    response: httpx.Response, status: int | None
) -> None:
    source, requests = source_answering(response)

    with pytest.raises(SourceQueryError) as error:
        await source.search_contracts(agency_code="850").run()

    assert error.value.code == "SOURCE_UNAVAILABLE"
    assert error.value.http_status == status
    assert "Nothing was retried" in error.value.public_message
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_a_failed_connection_is_reported_as_unavailable() -> None:
    source, requests = source_answering(httpx.ConnectError("refused"))

    with pytest.raises(SourceQueryError) as error:
        await source.search_contracts(agency_code="850").run()

    assert error.value.code == "SOURCE_UNAVAILABLE"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_a_stalled_source_is_a_timeout() -> None:
    source, _ = source_answering(httpx.ReadTimeout("slow"))

    with pytest.raises(SourceQueryError) as error:
        await source.search_contracts(agency_code="850").run()

    assert error.value.code == "SOURCE_TIMEOUT"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b'<?xml version="1.0"?><response><status><result>success</result></status></response>',
        b'<?xml version="1.0"?><response><status><result>odd</result></status></response>',
    ],
)
async def test_a_malformed_success_is_reported_as_unavailable(body: bytes) -> None:
    source, _ = source_answering(httpx.Response(200, content=body))

    with pytest.raises(SourceQueryError) as error:
        await source.search_contracts(agency_code="850").run()

    assert error.value.code == "SOURCE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_a_counted_page_without_rows_is_reported_as_unavailable() -> None:
    source, _ = source_answering(answer([], count=5))

    with pytest.raises(SourceQueryError) as error:
        await source.search_contracts(agency_code="850").run()

    assert error.value.code == "SOURCE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_a_byte_order_mark_or_declared_latin1_body_still_parses() -> None:
    latin = (
        '<?xml version="1.0" encoding="ISO-8859-1"?><response><status><result>success'
        "</result></status><result_records><record_count>1</record_count>"
        "<contract_transactions><transaction><contract_id>CT1</contract_id>"
        "<prime_vendor>CAF\u00c9 SA</prime_vendor></transaction></contract_transactions>"
        "</result_records></response>"
    ).encode("latin-1")
    source, _ = source_answering(httpx.Response(200, content=latin))
    found = await source.search_contracts(agency_code="850", category="revenue").run()
    assert found.result.rows[0]["prime_vendor"] == "CAF\u00c9 SA"

    bom = b"\xef\xbb\xbf" + answer([PRIME]).content
    source, _ = source_answering(httpx.Response(200, content=bom))
    found = await source.search_contracts(agency_code="850").run()
    assert found.result.returned_row_count == 1


@pytest.mark.asyncio
async def test_a_missing_filter_field_limits_the_result() -> None:
    row = {key: value for key, value in PRIME.items() if key != "prime_vendor"}
    source, _ = source_answering(answer([row]))

    found = await source.search_contracts(agency_code="850", vendor_name="IPC").run()

    assert found.result.completeness == Completeness.LIMITED
    assert found.warnings[0].startswith("Checkbook omitted these fields")


@pytest.mark.asyncio
async def test_lookups_run_one_at_a_time_and_pause_after_429() -> None:
    source, requests = source_answering(httpx.Response(429))
    first = source.search_contracts(agency_code="850")
    second = source.search_contracts(agency_code="850")

    results = await asyncio.gather(first.run(), second.run(), return_exceptions=True)

    assert len(requests) == 1
    assert all(isinstance(result, SourceQueryError) for result in results)
    with pytest.raises(SourceQueryError) as error:
        source.search_contracts(agency_code="850")
    assert error.value.code == "SOURCE_RATE_LIMITED"


def liro_page() -> list[dict[str, str]]:
    """Ten rows in source order: matches at positions 2, 4, 5, 7, and 9 (zero-based)."""
    other = PRIME | {"prime_vendor": "HAKS ENGINEERS"}
    liro = PRIME | {"prime_vendor": "LIRO ENGINEERS INC"}
    return [
        other | {"prime_contract_id": f"CT{index}"}
        if index not in {2, 4, 5, 7, 9}
        else liro | {"prime_contract_id": f"CT{index}"}
        for index in range(10)
    ]


@pytest.mark.asyncio
async def test_a_vendor_name_search_reads_the_scan_size_whatever_the_limit() -> None:
    assert VENDOR_NAME_SCAN_ROWS == 2_000
    source, requests = source_answering(answer(liro_page()))

    found = await source.search_contracts(agency_code="850", vendor_name="LIRO", limit=10).run()

    assert "<max_records>2000</max_records>" in requests[0].content.decode()
    assert [row["prime_contract_id"] for row in found.result.rows] == [
        "CT2", "CT4", "CT5", "CT7", "CT9",
    ]
    assert found.result.completeness == Completeness.COMPLETE
    assert any("Left out 5 of the 10 rows checked" in w for w in found.warnings)

    source, requests = source_answering(answer(liro_page()))
    await source.search_contracts(agency_code="850", limit=7).run()
    assert "<max_records>7</max_records>" in requests[0].content.decode()


@pytest.mark.asyncio
async def test_a_vendor_name_search_stops_at_limit_and_pages_from_the_next_row() -> None:
    source, requests = source_answering(answer(liro_page(), count=110))

    found = await source.search_contracts(
        agency_code="850", vendor_name="LIRO", limit=2, offset=100
    ).run()

    assert "<records_from>101</records_from>" in requests[0].content.decode()
    assert [row["prime_contract_id"] for row in found.result.rows] == ["CT2", "CT4"]
    # The second match is the fifth row of the page, so the call counts rows 101 to 105.
    assert found.result.next_query_args == {"offset": 105}
    assert found.result.completeness == Completeness.TRUNCATED
    assert "read rows 101 to 105, and 2 of those passed the vendor name check" in (
        found.warnings[0]
    )
    assert "stopped at the limit of 2 rows" in found.warnings[0]
    assert any("Left out 3 of the 5 rows checked" in w for w in found.warnings)


@pytest.mark.asyncio
async def test_the_next_page_after_a_cut_neither_skips_nor_repeats_a_match() -> None:
    page = liro_page()
    pages = []

    for offset in (0, 5, 8):
        source, _ = source_answering(answer(page[offset:], count=offset + len(page[offset:])))
        found = await source.search_contracts(
            agency_code="850", vendor_name="LIRO", limit=2, offset=offset
        ).run()
        pages.append(found)

    kept = [row["prime_contract_id"] for found in pages for row in found.result.rows]
    assert kept == ["CT2", "CT4", "CT5", "CT7", "CT9"]
    assert [found.result.next_query_args for found in pages] == [
        {"offset": 5},
        {"offset": 8},
        None,
    ]


@pytest.mark.asyncio
async def test_a_page_that_fills_limit_on_its_last_row_is_not_cut() -> None:
    source, _ = source_answering(answer(liro_page()[:5], count=5))

    found = await source.search_contracts(agency_code="850", vendor_name="LIRO", limit=2).run()

    assert found.result.next_query_args is None
    assert found.result.completeness == Completeness.COMPLETE


@pytest.mark.asyncio
async def test_an_answer_over_the_size_cap_is_reported_as_unavailable() -> None:
    assert MAX_RESPONSE_BYTES == 8 * 1024 * 1024
    big = b'<?xml version="1.0"?><response>' + b" " * MAX_RESPONSE_BYTES + b"</response>"
    source, requests = source_answering(httpx.Response(200, content=big))

    with pytest.raises(SourceQueryError) as error:
        await source.search_contracts(agency_code="850").run()

    assert error.value.code == "SOURCE_UNAVAILABLE"
    assert "larger than the 8 MB" in error.value.public_message
    assert "Nothing was retried" in error.value.public_message
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_an_answer_between_the_shared_and_own_caps_is_read() -> None:
    rows = [PRIME | {"prime_contract_purpose": "x" * 3000}] * 1500
    response = answer(rows)
    assert 4 * 1024 * 1024 < len(response.content) < MAX_RESPONSE_BYTES
    source, _ = source_answering(response)

    found = await source.search_contracts(agency_code="850", limit=200).run()

    assert found.result.returned_row_count == 200


def test_checkbook_waits_longer_than_the_shared_timeout() -> None:
    # Spending requests took up to 31 seconds on 2026-12-14.
    assert TIMEOUT_SECONDS >= 60


@pytest.mark.asyncio
async def test_a_suffixed_pin_is_one_exact_request() -> None:
    row = PRIME | {"prime_contract_pin": "00226W0002001A002"}
    source, requests = source_answering(answer([row]))

    found = await source.search_contracts(pin=" 00226w0002001a002 ").run()

    [request] = requests
    body = request.content.decode()
    assert "<name>pin</name><type>value</type><value>00226W0002001A002</value>" in body
    assert found.result.rows[0]["prime_contract_pin"] == "00226W0002001A002"
    [note] = [w for w in found.warnings if w.startswith(PIN_WARNING)]
    assert "tried 00226W0002001A002, in that order" in note
    assert "00226W0002001A002 had rows" in note
    assert "give a suffixed PIN" not in note


@pytest.mark.asyncio
async def test_a_base_pin_tries_amendment_suffixes_until_one_has_rows() -> None:
    row = PRIME | {"prime_contract_pin": "00226W0002001A002"}
    source, requests = source_answering(
        [answer([], count=0), answer([], count=0), answer([row]), answer([PRIME])]
    )

    found = await source.search_contracts(pin="00226W0002001").run()

    values = [
        r.content.decode().split("<name>pin</name><type>value</type><value>")[1].split("<")[0]
        for r in requests
    ]
    assert values == ["00226W0002001", "00226W0002001A001", "00226W0002001A002"]
    assert found.result.query == requests[-1].content.decode()
    assert [r["prime_contract_pin"] for r in found.result.rows] == ["00226W0002001A002"]
    [note] = [w for w in found.warnings if w.startswith(PIN_WARNING)]
    assert "tried 00226W0002001, 00226W0002001A001, 00226W0002001A002" in note
    assert "00226W0002001A002 had rows" in note


@pytest.mark.asyncio
async def test_a_base_pin_found_as_given_sends_one_request() -> None:
    row = PRIME | {"prime_contract_pin": "85626W0045001"}
    source, requests = source_answering(answer([row]))

    found = await source.search_contracts(pin="85626W0045001").run()

    assert len(requests) == 1
    assert found.result.returned_row_count == 1


@pytest.mark.asyncio
async def test_a_pin_found_in_no_form_says_what_was_tried() -> None:
    source, requests = source_answering([answer([], count=0)] * (PIN_SUFFIXES_TRIED + 1))

    found = await source.search_contracts(pin="84125W0007001").run()

    assert len(requests) == PIN_SUFFIXES_TRIED + 1
    assert found.warnings[0] == NO_MATCH_WARNING
    [note] = [w for w in found.warnings if w.startswith(PIN_WARNING)]
    assert f"84125W0007001A{PIN_SUFFIXES_TRIED:03d}, in that order" in note
    assert "none had rows" in note
    assert "give a suffixed PIN to try a later version" in note


@pytest.mark.asyncio
async def test_a_pin_walk_waits_between_requests() -> None:
    clock = Clock()
    stamps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        stamps.append(clock.now)
        return answer([], count=0)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pacing = LookupPacing("Test Checkbook", clock=clock.read, sleep=clock.sleep)
    source = CheckbookNyc(client=client, pacing=pacing)

    await source.search_contracts(pin="84125W0007001").run()

    assert len(stamps) == PIN_SUFFIXES_TRIED + 1
    assert all(later - earlier >= 1 for earlier, later in zip(stamps, stamps[1:], strict=False))


@pytest.mark.asyncio
async def test_the_next_page_of_a_pin_walk_goes_straight_to_the_matched_pin() -> None:
    row = PRIME | {"prime_contract_pin": "00226W0002001A001"}
    source, _ = source_answering([answer([], count=0), answer([row], count=3)])

    found = await source.search_contracts(pin="00226W0002001", limit=1).run()

    assert found.result.next_query_args == {"offset": 1}
    assert "with pin 00226W0002001A001." in found.warnings[0]


@pytest.mark.parametrize(
    "arguments",
    [
        {"pin": "1234"},
        {"pin": "85626W0045001%"},
        {"pin": "85626W 0045001"},
        {"pin": "85626W0045001</value>"},
        {"pin": "85626W0045001", "status": "pending"},
    ],
)
def test_an_invalid_pin_never_reaches_the_source(arguments: dict[str, Any]) -> None:
    source, requests = source_answering(answer([PRIME]))

    with pytest.raises(SourceQueryError) as error:
        source.search_contracts(**arguments)

    assert error.value.code == "INVALID_QUERY_ARGUMENT"
    assert error.value.argument == "pin"
    assert requests == []


@pytest.mark.asyncio
async def test_spending_by_contract_is_one_escaped_post_with_named_columns() -> None:
    source, requests = source_answering(spending([CHECK]))

    prepared = source.search_spending(contract_id="ct105720258804024", limit=20)
    assert requests == []
    found = await prepared.run()

    [request] = requests
    body = request.content.decode()
    assert prepared.host == CHECKBOOK_HOST
    assert request.method == "POST"
    assert str(request.url) == "https://www.checkbooknyc.com/api"
    assert body.startswith("<request><type_of_data>Spending</type_of_data>")
    assert "<records_from>1</records_from><max_records>20</max_records>" in body
    assert "<name>contract_id</name><type>value</type><value>CT105720258804024</value>" in body
    assert "<name>status</name>" not in body
    assert all(f"<column>{field}</column>" in body for field in SPENDING_FIELDS)
    assert found.result.query == body
    assert found.result.query_url is None
    assert found.result.dataset_id == "spending/citywide"
    assert found.result.completeness == Completeness.COMPLETE
    row = found.result.rows[0]
    assert (row["issue_date"], row["check_amount"], row["payee_name"]) == (
        "2024-12-18",
        "52662.50",
        "WINGGLEE LLC",
    )
    assert row["budget_code"] == "9217 (EMS OPERATIONS OTPS)"
    assert row["expense_category"] == "MEDICAL,SURGICAL & LAB SUPPLY"
    assert row["capital_project"] is None
    assert found.row_grain == SPENDING_ROW_GRAIN
    assert SPENDING_ORDER_WARNING in found.warnings
    assert SPENDING_SUB_VENDOR_WARNING not in found.warnings
    assert PAYEE_NAME_WARNING not in found.warnings


@pytest.mark.asyncio
async def test_spending_keeps_only_exact_contract_ids() -> None:
    longer = CHECK | {"contract_id": "CT1057202588040241"}
    source, _ = source_answering(spending([CHECK, longer]))

    found = await source.search_spending(contract_id="CT105720258804024").run()

    assert [row["contract_id"] for row in found.result.rows] == ["CT105720258804024"]
    assert any("left out 1 rows whose ID only starts with it" in w for w in found.warnings)


@pytest.mark.asyncio
async def test_spending_by_payee_lists_payee_names_and_sends_the_name() -> None:
    source, requests = source_answering(spending([CHECK], count=28))

    found = await source.search_spending(
        payee_name="  wingglee ", agency_code="057", fiscal_year=2025, limit=1
    ).run()

    body = requests[0].content.decode()
    assert "<name>payee_name</name><type>value</type><value>wingglee</value>" in body
    assert "<name>agency_code</name><type>value</type><value>057</value>" in body
    assert "<name>fiscal_year</name><type>value</type><value>2025</value>" in body
    assert PAYEE_NAME_WARNING in found.warnings
    assert any("1 distinct payee name: WINGGLEE LLC" in w for w in found.warnings)
    assert found.rules[0].startswith("Before you total or attribute amounts")
    assert found.result.completeness == Completeness.TRUNCATED
    assert found.result.next_query_args == {"offset": 1}
    assert found.warnings[0].startswith("Partial result: Checkbook counts 28 payment rows")


@pytest.mark.asyncio
async def test_spending_pages_from_the_offset() -> None:
    source, requests = source_answering(spending([CHECK], count=15440))

    found = await source.search_spending(
        agency_code="850", fiscal_year=2025, limit=1, offset=200
    ).run()

    assert "<records_from>201</records_from><max_records>1</max_records>" in (
        requests[0].content.decode()
    )
    assert found.result.next_query_args == {"offset": 201}
    assert any(w.startswith("This page skips the first 200 rows") for w in found.warnings)


@pytest.mark.asyncio
async def test_subcontractor_payments_get_their_own_warning() -> None:
    source, _ = source_answering(spending([CHECK, SUB_PAYMENT]))

    found = await source.search_spending(agency_code="850", fiscal_year=2025).run()

    assert SPENDING_SUB_VENDOR_WARNING in found.warnings
    assert [row["sub_vendor"] for row in found.result.rows] == ["No", "Yes"]
    assert any("sub_vendor Yes" in rule for rule in found.rules)


@pytest.mark.asyncio
async def test_no_payment_leads_the_spending_warnings() -> None:
    source, _ = source_answering(spending([], count=0))

    found = await source.search_spending(
        payee_name="GLEE", agency_code="057", fiscal_year=2025
    ).run()

    assert found.warnings[0] == SPENDING_NO_MATCH_WARNING
    assert found.result.completeness == Completeness.COMPLETE


@pytest.mark.asyncio
async def test_a_counted_payee_page_without_rows_says_to_give_the_start_of_the_name() -> None:
    # On 2026-12-14 payee_name PERFORMANCES (agency 002, fiscal 2025) counted 20 rows and
    # returned none.
    source, _ = source_answering(spending([], count=20))

    with pytest.raises(SourceQueryError) as error:
        await source.search_spending(
            payee_name="PERFORMANCES", agency_code="002", fiscal_year=2025
        ).run()

    assert error.value.code == "SOURCE_UNAVAILABLE"
    assert "counted 20 rows and returned none" in error.value.public_message
    assert "give the start of the name" in error.value.public_message


@pytest.mark.asyncio
async def test_spending_shares_the_pacing_of_contract_lookups() -> None:
    source, requests = source_answering(httpx.Response(429))

    with pytest.raises(SourceQueryError):
        await source.search_spending(contract_id="CT105720258804024").run()

    assert len(requests) == 1
    with pytest.raises(SourceQueryError) as error:
        source.search_contracts(agency_code="850")
    assert error.value.code == "SOURCE_RATE_LIMITED"


@pytest.mark.asyncio
async def test_a_spending_403_is_reported_as_unavailable_and_not_retried() -> None:
    source, requests = source_answering(httpx.Response(403, content=b"Incapsula incident"))

    with pytest.raises(SourceQueryError) as error:
        await source.search_spending(contract_id="CT105720258804024").run()

    assert error.value.code == "SOURCE_UNAVAILABLE"
    assert error.value.http_status == 403
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("arguments", "argument"),
    [
        ({}, None),
        ({"fiscal_year": 2025}, None),
        ({"payee_name": "WINGGLEE"}, "fiscal_year"),
        ({"agency_code": "850"}, "fiscal_year"),
        ({"payee_name": "WI", "fiscal_year": 2025}, "payee_name"),
        ({"payee_name": "WING.*", "fiscal_year": 2025}, "payee_name"),
        ({"payee_name": "WING(GLEE)", "fiscal_year": 2025}, "payee_name"),
        ({"payee_name": "-WINGGLEE", "fiscal_year": 2025}, "payee_name"),
        ({"payee_name": "A" * 101, "fiscal_year": 2025}, "payee_name"),
        ({"contract_id": "CT1%"}, "contract_id"),
        ({"contract_id": "CT1<x/>"}, "contract_id"),
        ({"agency_code": "85", "fiscal_year": 2025}, "agency_code"),
        ({"agency_code": "850", "fiscal_year": 25}, "fiscal_year"),
        ({"agency_code": "850", "fiscal_year": True}, "fiscal_year"),
        ({"contract_id": "CT105720258804024", "limit": 201}, "limit"),
        ({"contract_id": "CT105720258804024", "offset": -1}, "offset"),
    ],
)
def test_an_invalid_spending_search_never_reaches_the_source(
    arguments: dict[str, Any], argument: str | None
) -> None:
    source, requests = source_answering(spending([CHECK]))

    with pytest.raises(SourceQueryError) as error:
        source.search_spending(**arguments)

    assert error.value.code == "INVALID_QUERY_ARGUMENT"
    assert error.value.argument == argument
    assert requests == []
