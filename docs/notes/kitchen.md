# Recipes and ingredients (rumah makan, kafe, katering)

`apps/kitchen/` (`services.py` holds the logic), pages under `/books/resep/`: Resep, Bahan (stock, price,
dishes), Masak, Pemakaian bahan. Tests
`tests/test_recipes.py` (worked example in `KitchenBase`). The sidebar link shows only for a company that sells food
(`selling_ways` has `kuliner`; writing a recipe adds it, and it stays while a recipe exists); a company without recipes pays one query per invoice.

- **A sale does not change; the dish is cooked just before it.** `tax/sales.py:_cook` calls `cook_for_sale` before the shelf
  is checked: what the shelf lacks is cooked, ingredients leave at their cost (movement `cook_out`), the dish arrives at the
  sum (`cook_in`), then the ordinary sale books HPP. Persediaan only changes shape, so **cooking posts no entry**.
- **Two kinds of recipe:** `on_sale` (one portion, cooked per sale) and in advance (a batch of `portions`, recorded on Masak:
  sambal, rendang). An on-sale dish may be an ingredient of another; loops are refused.
- **A surat jalan cooks too** (catering: `sales_orders._cook`, `Cooking.delivery`); cancelling it uncooks. The invoice made from it
  takes the delivery's cost and cooks nothing. A kasir refund leaves a dish off the shelf unless ticked (`cooked_on_sale`).
- **Undoing:** voiding or editing the invoice uncooks (`undo_for`) and the ingredients come back at what they cost. Food really
  thrown away is a Penyesuaian stok "Barang rusak". A cooking made for an order cannot be cancelled by hand.
- **Short of ingredients** is refused by name. With stok minus allowed the dish is sold short (`provisional_costs`: at its
  recipe's cost) and the next cooking covers it.
- **Whole units only:** ingredients are counted in gram, ml or butir. "Tambah bahan" (`add_ingredient`) makes the product
  (price 0, its base unit) and the unit it is bought in. A price-0 product used in a recipe is hidden at the kasir
  (`ingredient_only`); the kasir shows portions the shelf still allows (`can_make`).
- **Buying per sak:** Beli tunai, Tagihan supplier and Pesanan pembelian take a unit from Satuan barang. The bill line keeps the
  exact amount (`BillItem.line_total`), quantity and `unit_price` are per base unit; an unknown unit is refused.
- **Rounding:** Rp312.345 for 25.000 g is Rp12,49 per gram, up to half a cent per gram off. "Persediaan sama dengan nilai stok"
  accepts a difference within `inventory_rounding.bound`; `run_books` books it after the month ends.
- **Permissions:** `stock.recipe` (write recipes, see margins), `stock.cook` (also Gudang).

- **The recipe form never sends a person away:** "Menu baru" makes the dish with its recipe (`add_dish`, one transaction) and
  "Bahan belum ada di daftar" adds an ingredient by fetch (`ingredient_list` answers JSON), so nothing typed is lost. An
  unpriced ingredient shows "Belum lengkap", never a partial cost. Masak previews what a batch will use per location; its
  rounding in the template mirrors `services._scaled`.

Not built: tables, open bills, notes per dish, kitchen tickets, service charge. **PBJT (the regional tax on food and drink) is not
calculated**: rate and rules need the tax consultant.
