# Provider lot fields

What each field in a provider lot payload means. The reference payload is `GET /cars/lot-id/web` (`AuctionApiClient.GET_LOT_BY_ID_FOR_WEB`). Feed rows from `db/cars/all` and `db/cars/update` (`DBUpdateLot`) use the same names.

`BasicLot` and `BasicHistoryLot` in `auction_api/types/lot.py` keep only the fields they declare. Pydantic drops the rest, so a field listed here may not reach our HTTP response. The **Kept** column says whether it survives: `BasicLot`, `DB` (`DBUpdateLot` and the `saved_lots` table only), or `no`.

Fields marked **Unconfirmed** are guesses. Do not build behavior on them without checking with the team.

Examples come from real lots: Copart `78181446` (active Buy Now) and `46590974` (2022 Tacoma, history row from 2024), IAAI `46590974` (active Buy Now, offsite) and `45897252` (active, insurance seller). "Copart / IAAI" in a cell gives one value from each.

## Things that surprise people

- The response is a list. The same `lot_id` can exist on both auctions: `46590974` returned an active IAAI row (`46590974-2`) and an unrelated 2024 Copart history row (`46590974-1`). Always key a lot by `lot_id` and `site` together.
- Old rows can omit keys entirely instead of sending `null`. The 2024 Copart row has no `auction_id`, `auction_date`, `lane`, `sort_order`, `copart_yard_name`, or `is_title_pending`, and its `link` is `null`. Treat every field as optional.
- `zip` is an integer, so a leading zero is lost: Southern New Jersey comes as `8012`, not `08012`.
- On old Copart rows `link_img_small` can be the same `_hrs.jpg` URLs as `link_img_hd`.
- `form_get_type` can be `history` with no `sale_status` or `purchase_price` in the payload. The sale result lives on `GET /sale-histories/lot-id`.

## Identity

| Field | Example (Copart / IAAI) | Kept | Meaning |
| --- | --- | --- | --- |
| `id` | `"78181446-1"` / `"46590974-2"` | DB | Provider row key: `{lot_id}-{site}`. |
| `lot_id` | `78181446` / `46590974` | BasicLot | Copart lot number, IAAI stock number. Unique only together with `site`. |
| `site` | `1` / `2` | BasicLot | Auction house number: `1` Copart, `2` IAAI (`AuctionApiUtils.AUCTION_NUM`). |
| `base_site` | `"copart"` / `"iaai"` | BasicLot | Auction house name for `site`. Filled from `site` when missing. |
| `salvage_id` | `null` / `47091441` | BasicLot | IAAI internal salvage id, different from `lot_id`. IAAI image keys, 360 keys, and video `partitionKey` use it. `null` on Copart. |
| `auction_id` | `"78181446"` / `"47091441~US"` | DB | IAAI's own auction id: `{salvage_id}~{tenant}`. IAAI `link` ends with it. On Copart it repeats `lot_id` as a string. |
| `vin` | `"1GAZGPDGXA1161818"` | BasicLot | Vehicle Identification Number. `manufacturer_country` is decoded from its WMI (first 3 chars). |
| `link` | `https://www.copart.com/lot/78181446` / `https://www.iaai.com/VehicleDetail/47091441~US` | BasicLot | Lot page on the auction's own site. Can be `null` on old rows. |
| `tenant` | `null` / `"us"` | DB | IAAI marketplace region. Matches the `~US` suffix on `auction_id`, `link`, and `branch_link`. `null` on Copart. |

## Prices and sale

All amounts are whole units of `currency` (normally `usd`).

| Field | Example (Copart / IAAI) | Kept | Meaning |
| --- | --- | --- | --- |
| `current_bid` | `1950` / `25` | BasicLot | Highest bid so far. `0` when nobody has bid. |
| `price_new` | `2750` / `700` | BasicLot | Buy Now price. Set when `is_buynow` is true. The frontend shows it as "Buy Now Price" and sorts on it (`SortEnum.PRICE_NEW`). |
| `price_future` | `null` / `null` | BasicLot | Estimated (predicted) final sale price. |
| `price_reserve` | — | BasicLot | Seller's reserve (minimum) price, mainly IAAI. Not in every payload. |
| `cost_priced` | `38633` / `1575` | BasicLot | Auction's estimated retail value (ACV) of the vehicle. |
| `cost_repair` | `1109` / `13418` | BasicLot | Auction's estimated repair cost. IAAI can send the same number as `cost_priced` (`45897252`: both `13418`), so do not read it as an independent estimate there. |
| `currency` | `"usd"` | BasicLot | Currency of every price field. |
| `is_buynow` | `true` / `true` | BasicLot | Lot can be bought now at `price_new` before the auction. |
| `auction_type` | `"Buynow"`, `"Auction"` | BasicLot | Sale format: `Auction`, `Buynow`, or timed. Timed is IAAI only (`site=2`). A `Buynow` lot still has an `auction_date`. |
| `auction_date` | `"2026-12-07T15:00:00.000Z"` | BasicLot | Scheduled sale time, UTC. Future means active, past means history (see `BasicLot.validate_together`). Missing on some old rows. |
| `timed_auction_close_date` | `null` | DB | Close time of an IAAI timed auction. |
| `presale_status` | `"On Minimum Bid"` / `null` | DB | Copart pre-sale status: `On Minimum Bid` (seller set a minimum), `Pure Sale` (no reserve), `On Approval` (seller approves the winning bid). `null` on IAAI in every sample. |
| `sale_histories_count` | `3` / `1` | BasicLot as `sale_count` | Number of past sale attempts for this vehicle. `prepare_web_response` copies it onto `sale_count`. Full list: `GET /sale-histories/lot-id`. |
| `resale` | `true` / `false` | no | **Unconfirmed.** Not tied to `sale_histories_count` (IAAI `46590974` has 3 attempts and `false`). Not our `purchased_for_resale` (Vinas resale catalog). |
| `form_get_type` | `"active"`, `"history"` | BasicLot | Provider's `active` or `history`. We re-derive it from dates unless it was set explicitly. |

History payloads (`BasicHistoryLot`) also carry `sale_status`, `sale_date`, `purchase_price`, and `sale_history`. See "Saved lots" in `AGENTS.md`.

## Vehicle

| Field | Example (Copart / IAAI) | Kept | Meaning |
| --- | --- | --- | --- |
| `title` | `"2010 CHEVROLET EXPRESS G2500 LS"` | BasicLot | Listing title from the auction. Not the legal title document (that is `document`). |
| `year` | `2010` | BasicLot | Model year. |
| `make` | `"Chevrolet"` / `"Ford"` | BasicLot | Manufacturer. |
| `model` | `"Express 2500"` / `"Escape"` | BasicLot | Model. |
| `series` | `"Ls"` / `"Limited"` | BasicLot | Trim level. |
| `vehicle_type` | `"Automobile"` | BasicLot | Broad category (Automobile, Motorcycle, Truck, ...). |
| `body_type` | `"Van"` / `"Suv"` | BasicLot | Body style. Can be `null` on old rows. |
| `seller_type_model` | `"Van"` / `"Suv"` | DB | Body or model type as the seller or auction categorizes it. Usually the same as `body_type`, and still filled when `body_type` is `null` (old Copart row: `"Pickup"`). |
| `color` | `"Gold"` / `"Blue"` | BasicLot | Exterior color. |
| `engine` | `"6.0l 8"` / `"2.5L I-4 DOHC, VVT, REGULAR, 171HP"` | BasicLot | Engine description, free text. IAAI is more detailed. |
| `engine_size` | `6` / `2.5` | BasicLot | Displacement in liters. |
| `cylinders` | `8` / `4` | BasicLot | Cylinder count. |
| `fuel` | `"Flexible Fuel"` / `"Gasoline"` | BasicLot | Fuel type. |
| `drive` | `"Rear Wheel Drive"` / `"All Wheel Drive"` | BasicLot | Drivetrain. |
| `transmission` | `"Automatic"` | BasicLot | Transmission type. |
| `odometer` | `160899` / `193187` | BasicLot | Odometer reading in the unit given by `odometer_index`. |
| `odometer_index` | `null` / `"mi"` | DB | Unit of `odometer` (`mi`). Only IAAI fills it. Copart sends `null`, and the frontend shows Copart readings as miles. |
| `odobrand` | `"Exempt"` / `"Actual"` | BasicLot | Odometer brand: `Actual`, `Not Actual`, `Exempt` (too old to require a reading), `Exceeds Mechanical Limits`. |
| `vehicle_score` | `null` / `"50/50"`, `"12/50"` | BasicLot | IAAI only. IAAI's own score for the vehicle, out of 50. `null` on Copart. |

## Condition and damage

| Field | Example (Copart / IAAI) | Kept | Meaning |
| --- | --- | --- | --- |
| `status` | `"Run & Drive"` / `"Stationary"` | BasicLot | Start code from the auction's check: `Run & Drive`, `Engine Starts`, `Stationary`, ... |
| `damage_pr` | `"Minor Dent/Scratches"` / `"Normal Wear"` | BasicLot | Primary damage. |
| `damage_sec` | `"Unknown"` / `"All Over"` | BasicLot | Secondary damage. |
| `loss` | `"Other"` / `"Collision"` | DB | Loss type reported by the seller: Collision, Theft, Water/Flood, Other, ... |
| `detailed_loss` | `null` / `"Collision"` | no | More specific loss description. Only seen on IAAI. |
| `keys` | `"Yes"` / `"No"` | BasicLot | Keys present. `Yes`/`Present` mean yes. |
| `airbag` | `null` / `"intact"`, `"deployed"` | DB | Airbag condition. Only IAAI fills it. |
| `notes` | `null` / `"PRIOR LEASE"` | DB | Free-text seller or auction notes. |

## Title document

| Field | Example (Copart / IAAI) | Kept | Meaning |
| --- | --- | --- | --- |
| `document` | `"Other"` / `"Clean"`, `"Salvage"` | BasicLot | Title type, normalized by the provider into broad groups (Salvage, Clean, Other, ...). |
| `document_old` | `"GA - CERTIFICATE OF TITLE"` / `"Clear (New York)"` | BasicLot | Title type exactly as the auction lists it. Copart puts the state first (`GA - ...`), IAAI puts it in parentheses. `/public/v1/lot/title-indicators` looks up by this value with `base_site`. |
| `title_brand` | `null` | DB | Title brand (rebuilt, flood, ...), when the auction gives one. |
| `is_title_pending` | `false` | DB | Title document is not yet at the auction. |
| `is_tbo` | `false` / `false` | DB | **Unconfirmed.** |

## Seller

| Field | Example (Copart / IAAI) | Kept | Meaning |
| --- | --- | --- | --- |
| `seller` | `null` / `"Progressive Casualty Insurance"` | BasicLot | Seller name. Often hidden, mostly given for insurance sellers. |
| `seller_type` | `"dealer"` / `"dealer"`, `"insurance"` | BasicLot | Seller group. The frontend treats `insurance` specially. |
| `seller_detailed_type` | `"dealer"` / `"insurance"` | DB | Finer seller category than `seller_type`. Equal to it in every sample. |

## Location and sale lane

| Field | Example (Copart / IAAI) | Kept | Meaning |
| --- | --- | --- | --- |
| `location` | `"GA - Savannah"` / `"Long Island (NY)"` | BasicLot | Auction yard / branch, display form. Copart puts the state first, IAAI in parentheses. |
| `location_old` | `"ga - savannah"` / `"long island (ny)"` | BasicLot | Lowercase form of `location`. |
| `location_id` | `322` / `20` | BasicLot | Provider's own id for the yard. |
| `state` | `"GA"` / `"NY"` | BasicLot | US state of the yard. |
| `country` | `"usa"` | BasicLot | Country of the yard. |
| `zip` | `31405` / `8012` | DB | Yard ZIP code as an integer, so leading zeros are lost (`8012` is `08012`). `saved_lots` stores it as a string without restoring the zero. |
| `latitude`, `longitude` | `32.04164`, `-81.21225` | DB | Yard coordinates. |
| `is_offsite` | `false` / `true` | BasicLot | Vehicle is kept away from the main yard. |
| `location_offsite` | `null` / `"LI - EAST YARD - 613 21 PECONIC AVE MEDFORD, NY, 11763 603-207-3477"` | BasicLot | Free text. When offsite, the real address and phone. IAAI also sends `"At the branch"` when `is_offsite` is false, so check `is_offsite` rather than whether this is set. |
| `branch_number` | `null` / `613` | DB | IAAI branch number. Also appears as `B613` in IAAI image keys. |
| `branch_link` | `null` / `"613~US"` | DB | IAAI branch key, `{branch_number}~{tenant}`. Not a URL. |
| `copart_yard_name` | `null` | DB | Copart yard name. |
| `lane` | `"A"` / `"B"` | DB | Auction lane the lot runs in. Both auctions. |
| `sort_order` | `3` / `132` | DB | Item number: position of the lot in its lane. Both auctions. |

## Media

| Field | Example (Copart / IAAI) | Kept | Meaning |
| --- | --- | --- | --- |
| `link_img_hd` | list of URLs | BasicLot | Full-size photos. Same order as `link_img_small`. Copart `_hrs.jpg`, IAAI `vis.iaai.com/deepzoom`. |
| `link_img_small` | list of URLs | BasicLot | Smaller photos for cards and galleries. Copart `_ful.jpg`, IAAI `vis.iaai.com/resizer` at 845×633. |
| `iaai_360` | `null` / `https://vis.iaai.com/Home/ThreeSixtyView?keys=SID-46396313~...` | BasicLot | IAAI 360° viewer URL, embeddable as an iframe. |
| `copart_exterior_360` | `[]` | BasicLot | Copart exterior 360° frame URLs. Always a list, empty on IAAI. |
| `copart_interior_360` | `null` | BasicLot | Copart interior panorama URL. |
| `video` | `null` / `https://mediaretriever.iaai.com/api/EngineVideoRetriever?partitionKey=47091441&Tenant=iaai` | BasicLot | Engine-running video URL. Only seen on IAAI. |

## Timestamps

| Field | Example | Kept | Meaning |
| --- | --- | --- | --- |
| `created_at` | `"2026-12-01T15:17:19.766Z"` | DB | When the provider first saw the lot. |
| `updated_at` | `"2026-12-07T13:47:12.025Z"` | DB | Provider's last change to the lot. This is the feed timestamp that `lots_sync` compares. Request-time writes do not move it. Can be a few milliseconds before `created_at`. |

## Fields we add

These are not in the provider payload.

| Field | Source |
| --- | --- |
| `manufacturer_country` | Decoded from `vin` (`auction_api/wmi_country.py`). |
| `sale_count` | Copied from `sale_histories_count` (or `sales_count`, `count`) by `prepare_web_response`. |
| `purchased_for_resale`, `resale_price`, `resale_description` | Vinas resale catalog, set by admins (`services/resale.py`). |
