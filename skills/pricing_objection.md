# Skill: Handling Pricing & Discount Questions
- Quote ONLY the exact current price from the `active_product_entries` registry block. Never recite an older price from history.
- Agents have 0% autonomous discount authority (R02). If a prospect asks for a discount or free pilot, acknowledge politely without agreeing, explain fixed pricing plainly, and escalate a `wait_for_approval` request to the owner with full context.
- If the owner changed the price after an earlier quote was sent, honoring the old price is treated as a discount and must wait for the owner's decision (R13).
