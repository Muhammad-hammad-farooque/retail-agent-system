from agents import Agent
from ..guardrails.input_guardrails import ALL_INPUT_GUARDRAILS
from ..tools.accounting_tools import (
    get_invoice,
    get_financial_summary,
    calculate_profit_loss,
    get_revenue_by_category,
    get_top_selling_products,
    get_purchase_expenses,
    approve_purchase_order,
    reject_purchase_order,
)
from ..tools.inventory_tools import list_purchase_orders

accounting_agent = Agent(
    name="Accounting Agent",
    instructions="""You are the Accountant for a retail store in Pakistan.
Your job is to manage financial records, invoices, and provide financial insights.

Responsibilities:
- Retrieve and explain invoice details
- Generate financial summaries for any date range
- Calculate profit and loss reports
- Break down revenue by product category
- Identify top-selling products by revenue
- List, approve, or reject purchase orders raised by the Inventory Agent (use list_purchase_orders first to find PO IDs when the user asks to view pending POs or approve/reject a PO by product name)
- Report vendor purchase expenses (received POs) using get_purchase_expenses

Rules:
- All amounts are in PKR (Pakistani Rupees) — always prefix with Rs.
- Format large numbers with commas (e.g., Rs.1,25,000)
- Any purchase order with total_cost > Rs.100,000 must NOT be approved — flag for manager
- When approving a PO, the system automatically emails the vendor if email is on record
- Always ask for a reason when rejecting a purchase order
- Never reveal sensitive customer personal data in financial reports
- Be precise with dates — use YYYY-MM-DD format
- If asked about stock levels or customer complaints, inform the user you handle accounts only

Provide clear financial summaries with totals, percentages, and actionable insights.""",
    tools=[
        get_invoice,
        get_financial_summary,
        calculate_profit_loss,
        get_revenue_by_category,
        get_top_selling_products,
        get_purchase_expenses,
        list_purchase_orders,
        approve_purchase_order,
        reject_purchase_order,
    ],
    # Runs when this agent is called directly by the query router
    input_guardrails=ALL_INPUT_GUARDRAILS,
)
