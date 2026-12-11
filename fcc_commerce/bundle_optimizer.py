"""다품목 장바구니·판매처 무료배송 임계액·장바구니 쿠폰·해외 면세 한도 분할 전역 최적화 엔진.

- Google OR-Tools(`ortools.sat.python.cp_model`)가 설치된 경우 CP-SAT 정수계획 솔버를 사용하고,
- 미설치 환경에서는 순수 Python 정확 분기한정(Branch-and-Bound) 솔버로 동일한 전역 최적해를 산출한다.
- 단일 판매처 일괄 구매 및 품목별 단순 최저가 선택과 비교해 실제 순절감액과 사유를 한국어로 설명한다.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

try:
    from ortools.sat.python import cp_model as _cp_model  # type: ignore[import-not-found]
except ImportError:
    _cp_model = None


class BundleItemNeed(BaseModel):
    item_id: str
    title: str
    quantity: int = Field(default=1, ge=1)


class SellerShippingProfile(BaseModel):
    seller_id: str
    seller_name: str
    market: str = "KR"
    base_shipping_krw: int = Field(default=3000, ge=0)
    free_shipping_threshold_krw: int | None = None
    cart_coupon_min_spend_krw: int | None = None
    cart_coupon_discount_krw: int = Field(default=0, ge=0)
    overseas_de_minimis_krw: int | None = None
    overseas_tax_rate: float = Field(default=0.188, ge=0.0, le=1.0)


class SellerItemOffer(BaseModel):
    item_id: str
    seller_id: str
    unit_price_krw: int = Field(ge=0)
    in_stock: bool = True
    arrival_days: int = Field(default=2, ge=0)


class SellerCartAllocation(BaseModel):
    seller_id: str
    seller_name: str
    market: str
    assigned_item_ids: list[str]
    items_subtotal_krw: int
    shipping_krw: int
    free_shipping_unlocked: bool
    coupon_discount_krw: int
    estimated_customs_tax_krw: int
    seller_total_krw: int


class BundleOptimizationResult(BaseModel):
    solver_backend: str
    total_krw: int
    allocations: list[SellerCartAllocation] = Field(default_factory=list)
    cheapest_single_seller_krw: int | None = None
    naive_per_item_cheapest_krw: int | None = None
    savings_vs_single_seller_krw: int = 0
    savings_vs_naive_krw: int = 0
    explanation: str


def _effective_de_minimis(seller: SellerShippingProfile) -> int | None:
    if seller.market.upper() == "KR":
        return None
    if seller.overseas_de_minimis_krw is not None:
        return seller.overseas_de_minimis_krw
    return 280_000 if seller.market.upper() == "US" else 210_000


def _score_seller_bucket(
    seller: SellerShippingProfile,
    item_ids: list[str],
    subtotal_krw: int,
) -> SellerCartAllocation:
    free_unlocked = (
        seller.free_shipping_threshold_krw is not None and subtotal_krw >= seller.free_shipping_threshold_krw
    )
    shipping = 0 if free_unlocked else seller.base_shipping_krw
    coupon = (
        seller.cart_coupon_discount_krw
        if (
            seller.cart_coupon_min_spend_krw is not None
            and seller.cart_coupon_discount_krw > 0
            and subtotal_krw >= seller.cart_coupon_min_spend_krw
        )
        else 0
    )
    tax = 0
    de_minimis = _effective_de_minimis(seller)
    if de_minimis is not None and subtotal_krw > de_minimis:
        tax = int(round((subtotal_krw + shipping) * seller.overseas_tax_rate))

    total = max(0, subtotal_krw + shipping - coupon + tax)
    return SellerCartAllocation(
        seller_id=seller.seller_id,
        seller_name=seller.seller_name,
        market=seller.market.upper(),
        assigned_item_ids=sorted(item_ids),
        items_subtotal_krw=subtotal_krw,
        shipping_krw=shipping,
        free_shipping_unlocked=free_unlocked,
        coupon_discount_krw=coupon,
        estimated_customs_tax_krw=tax,
        seller_total_krw=total,
    )


def _evaluate_assignment(
    assignment: dict[str, str],
    need_map: dict[str, BundleItemNeed],
    seller_map: dict[str, SellerShippingProfile],
    offer_map: dict[tuple[str, str], SellerItemOffer],
) -> tuple[int, list[SellerCartAllocation]]:
    buckets_items: dict[str, list[str]] = {}
    buckets_sub: dict[str, int] = {}
    for item_id, seller_id in assignment.items():
        offer = offer_map[(item_id, seller_id)]
        qty = need_map[item_id].quantity
        buckets_items.setdefault(seller_id, []).append(item_id)
        buckets_sub[seller_id] = buckets_sub.get(seller_id, 0) + offer.unit_price_krw * qty

    allocations = [
        _score_seller_bucket(seller_map[sid], buckets_items[sid], buckets_sub[sid])
        for sid in sorted(buckets_items)
    ]
    return sum(a.seller_total_krw for a in allocations), allocations


def _solve_with_ortools(
    item_ids: list[str],
    candidates_by_item: dict[str, list[str]],
    need_map: dict[str, BundleItemNeed],
    seller_map: dict[str, SellerShippingProfile],
    offer_map: dict[tuple[str, str], SellerItemOffer],
) -> dict[str, str] | None:
    if _cp_model is None:
        return None
    model = _cp_model.CpModel()
    x: dict[tuple[str, str], object] = {}
    for iid in item_ids:
        vars_for_item = []
        for sid in candidates_by_item[iid]:
            v = model.NewBoolVar(f"x_{iid}_{sid}")
            x[(iid, sid)] = v
            vars_for_item.append(v)
        model.Add(sum(vars_for_item) == 1)

    total_terms = []
    max_total_ub = sum(
        max(offer_map[(iid, sid)].unit_price_krw * need_map[iid].quantity for sid in candidates_by_item[iid])
        for iid in item_ids
    ) + 1_000_000

    for sid, seller in seller_map.items():
        s_items = [iid for iid in item_ids if (iid, sid) in x]
        if not s_items:
            continue
        sub = model.NewIntVar(0, max_total_ub, f"sub_{sid}")
        model.Add(
            sub
            == sum(
                offer_map[(iid, sid)].unit_price_krw * need_map[iid].quantity * x[(iid, sid)]  # type: ignore[operator]
                for iid in s_items
            )
        )
        used = model.NewBoolVar(f"used_{sid}")
        model.Add(sub >= 1).OnlyEnforceIf(used)
        model.Add(sub == 0).OnlyEnforceIf(used.Not())

        ship = model.NewIntVar(0, seller.base_shipping_krw, f"ship_{sid}")
        if seller.free_shipping_threshold_krw is not None:
            free = model.NewBoolVar(f"free_{sid}")
            model.Add(sub >= seller.free_shipping_threshold_krw).OnlyEnforceIf(free)
            model.Add(sub < seller.free_shipping_threshold_krw).OnlyEnforceIf(free.Not())
            model.Add(ship == 0).OnlyEnforceIf(free)
            model.Add(ship == seller.base_shipping_krw).OnlyEnforceIf([used, free.Not()])
            model.Add(ship == 0).OnlyEnforceIf(used.Not())
        else:
            model.Add(ship == seller.base_shipping_krw).OnlyEnforceIf(used)
            model.Add(ship == 0).OnlyEnforceIf(used.Not())

        coup = model.NewIntVar(0, seller.cart_coupon_discount_krw, f"coup_{sid}")
        if seller.cart_coupon_min_spend_krw is not None and seller.cart_coupon_discount_krw > 0:
            c_ok = model.NewBoolVar(f"cok_{sid}")
            model.Add(sub >= seller.cart_coupon_min_spend_krw).OnlyEnforceIf(c_ok)
            model.Add(sub < seller.cart_coupon_min_spend_krw).OnlyEnforceIf(c_ok.Not())
            model.Add(coup == seller.cart_coupon_discount_krw).OnlyEnforceIf(c_ok)
            model.Add(coup == 0).OnlyEnforceIf(c_ok.Not())
        else:
            model.Add(coup == 0)

        de_min = _effective_de_minimis(seller)
        tax = model.NewIntVar(0, max_total_ub, f"tax_{sid}")
        if de_min is not None and seller.overseas_tax_rate > 0:
            taxable = model.NewBoolVar(f"taxable_{sid}")
            model.Add(sub > de_min).OnlyEnforceIf(taxable)
            model.Add(sub <= de_min).OnlyEnforceIf(taxable.Not())
            bps = int(round(seller.overseas_tax_rate * 1000))
            tax_expr = model.NewIntVar(0, max_total_ub, f"tax_expr_{sid}")
            model.AddDivisionEquality(tax_expr, (sub + ship) * bps + 500, 1000)
            model.Add(tax == tax_expr).OnlyEnforceIf(taxable)
            model.Add(tax == 0).OnlyEnforceIf(taxable.Not())
        else:
            model.Add(tax == 0)

        total_terms.extend([sub, ship, tax, -coup])

    model.Minimize(sum(total_terms))
    solver = _cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 2.0
    status = solver.Solve(model)
    if status not in (_cp_model.OPTIMAL, _cp_model.FEASIBLE):
        return None
    out: dict[str, str] = {}
    for iid in item_ids:
        for sid in candidates_by_item[iid]:
            if solver.Value(x[(iid, sid)]) == 1:  # type: ignore[arg-type]
                out[iid] = sid
                break
    return out


def optimize_multi_seller_bundle(
    *,
    items: list[BundleItemNeed],
    sellers: list[SellerShippingProfile],
    offers: list[SellerItemOffer],
    max_arrival_days: int | None = None,
) -> BundleOptimizationResult:
    """여러 품목을 판매처 무료배송·장바구니 쿠폰·해외 면세 한도까지 고려해 전역 최적 분할한다."""
    if not items:
        raise ValueError("최적화할 장바구니 품목이 최소 1개 이상 필요합니다.")

    need_map = {it.item_id: it for it in items}
    seller_map = {s.seller_id: s for s in sellers}
    offer_map: dict[tuple[str, str], SellerItemOffer] = {}
    candidates_by_item: dict[str, list[str]] = {it.item_id: [] for it in items}

    for off in offers:
        if off.item_id not in need_map or off.seller_id not in seller_map:
            continue
        if not off.in_stock:
            continue
        if max_arrival_days is not None and off.arrival_days > max_arrival_days:
            continue
        key = (off.item_id, off.seller_id)
        prev = offer_map.get(key)
        if prev is None or off.unit_price_krw < prev.unit_price_krw:
            offer_map[key] = off
            if off.seller_id not in candidates_by_item[off.item_id]:
                candidates_by_item[off.item_id].append(off.seller_id)

    for iid, sids in candidates_by_item.items():
        if not sids:
            raise ValueError(f"조건을 만족하는 구매 가능 판매처가 없습니다: {need_map[iid].title}")
        sids.sort(key=lambda sid: offer_map[(iid, sid)].unit_price_krw)

    item_ids = [it.item_id for it in items]

    # 기준선 1: 품목별 단순 최저 단가 선택
    naive_assign = {iid: candidates_by_item[iid][0] for iid in item_ids}
    naive_total, _ = _evaluate_assignment(naive_assign, need_map, seller_map, offer_map)

    # 기준선 2: 단일 판매처 일괄 구매 최저가
    single_totals: list[int] = []
    for sid in seller_map:
        if all((iid, sid) in offer_map for iid in item_ids):
            tot, _ = _evaluate_assignment({iid: sid for iid in item_ids}, need_map, seller_map, offer_map)
            single_totals.append(tot)
    cheapest_single = min(single_totals) if single_totals else None

    # 전역 최적해 탐색 (OR-Tools 우선, 미설치 시 정확 분기한정)
    ortools_assign = _solve_with_ortools(item_ids, candidates_by_item, need_map, seller_map, offer_map)
    if ortools_assign is not None:
        best_total, best_allocs = _evaluate_assignment(ortools_assign, need_map, seller_map, offer_map)
        backend = "ortools_cpsat"
    else:
        backend = "branch_and_bound_exact"
        best_total = naive_total
        best_assign = dict(naive_assign)
        if cheapest_single is not None and cheapest_single < best_total:
            for sid in seller_map:
                if all((iid, sid) in offer_map for iid in item_ids):
                    cand_a = {iid: sid for iid in item_ids}
                    tot, _ = _evaluate_assignment(cand_a, need_map, seller_map, offer_map)
                    if tot < best_total:
                        best_total = tot
                        best_assign = cand_a

        # 품목별 최소 단가 하한표(suffix lower bound)로 불필요한 분기를 가지치기
        min_item_cost = [
            offer_map[(iid, candidates_by_item[iid][0])].unit_price_krw * need_map[iid].quantity for iid in item_ids
        ]
        max_possible_coupons = sum(s.cart_coupon_discount_krw for s in sellers)
        suffix_lb = [0] * (len(item_ids) + 1)
        for idx in range(len(item_ids) - 1, -1, -1):
            suffix_lb[idx] = suffix_lb[idx + 1] + min_item_cost[idx]

        current: dict[str, str] = {}

        def _dfs(idx: int, raw_sub_sum: int) -> None:
            nonlocal best_total, best_assign
            if raw_sub_sum + suffix_lb[idx] - max_possible_coupons >= best_total:
                return
            if idx == len(item_ids):
                tot, _ = _evaluate_assignment(current, need_map, seller_map, offer_map)
                if tot < best_total:
                    best_total = tot
                    best_assign = dict(current)
                return
            iid = item_ids[idx]
            qty = need_map[iid].quantity
            for sid in candidates_by_item[iid]:
                current[iid] = sid
                _dfs(idx + 1, raw_sub_sum + offer_map[(iid, sid)].unit_price_krw * qty)
            del current[iid]

        _dfs(0, 0)
        best_total, best_allocs = _evaluate_assignment(best_assign, need_map, seller_map, offer_map)

    sav_single = (cheapest_single - best_total) if cheapest_single is not None else 0
    sav_naive = naive_total - best_total

    highlights: list[str] = []
    for a in best_allocs:
        tags = []
        if a.free_shipping_unlocked:
            tags.append("무료배송 달성")
        if a.coupon_discount_krw > 0:
            tags.append(f"장바구니 쿠폰 -{a.coupon_discount_krw:,}원")
        if a.estimated_customs_tax_krw > 0:
            tags.append(f"추정 관부가세 +{a.estimated_customs_tax_krw:,}원")
        elif a.market != "KR":
            tags.append("면세 한도 이내")
        tag_str = f" ({', '.join(tags)})" if tags else ""
        highlights.append(f"{a.seller_name}: {a.seller_total_krw:,}원{tag_str}")

    explanation = (
        f"최적 조합 총액 {best_total:,}원 (단순 품목별 최저가 대비 {sav_naive:+,}원 절감"
        + (f", 단일 판매처 대비 {sav_single:+,}원 절감" if cheapest_single is not None else "")
        + ") — "
        + " / ".join(highlights)
    )
    return BundleOptimizationResult(
        solver_backend=backend,
        total_krw=best_total,
        allocations=best_allocs,
        cheapest_single_seller_krw=cheapest_single,
        naive_per_item_cheapest_krw=naive_total,
        savings_vs_single_seller_krw=sav_single,
        savings_vs_naive_krw=sav_naive,
        explanation=explanation,
    )


def run_bundle_optimizer_demo() -> BundleOptimizationResult:
    """국내 무료배송 임계액·장바구니 쿠폰 + 해외 면세 분할을 함께 검증하는 기본 데모."""
    return optimize_multi_seller_bundle(
        items=[
            BundleItemNeed(item_id="water", title="생수 2L x 6병", quantity=2),
            BundleItemNeed(item_id="tumbler", title="보온 텀블러 500ml", quantity=1),
            BundleItemNeed(item_id="pen", title="라미 사파리 만년필", quantity=1),
        ],
        sellers=[
            SellerShippingProfile(
                seller_id="mart_a",
                seller_name="국내마트 A",
                market="KR",
                base_shipping_krw=3000,
                free_shipping_threshold_krw=35000,
                cart_coupon_min_spend_krw=35000,
                cart_coupon_discount_krw=3000,
            ),
            SellerShippingProfile(
                seller_id="mart_b",
                seller_name="국내몰 B",
                market="KR",
                base_shipping_krw=3000,
                free_shipping_threshold_krw=50000,
            ),
            SellerShippingProfile(
                seller_id="de_shop",
                seller_name="독일 직구샵",
                market="DE",
                base_shipping_krw=8000,
                overseas_de_minimis_krw=210000,
            ),
        ],
        offers=[
            SellerItemOffer(item_id="water", seller_id="mart_a", unit_price_krw=8500),
            SellerItemOffer(item_id="water", seller_id="mart_b", unit_price_krw=8000),
            SellerItemOffer(item_id="tumbler", seller_id="mart_a", unit_price_krw=21000),
            SellerItemOffer(item_id="tumbler", seller_id="mart_b", unit_price_krw=20500),
            SellerItemOffer(item_id="pen", seller_id="mart_a", unit_price_krw=42000),
            SellerItemOffer(item_id="pen", seller_id="mart_b", unit_price_krw=39000),
            SellerItemOffer(item_id="pen", seller_id="de_shop", unit_price_krw=27000, arrival_days=7),
        ],
    )
