# Wise for Securo

A [Securo](https://github.com/securo-finance/securo) plugin that syncs your [Wise](https://wise.com) account with a **read-only API token**. It can't send or move money.

It works like the banks Securo connects to itself: you connect it from **+ Connect Bank**, it shows under **Bank Connections**, and its records carry the synced badge. Securo writes them, matching each one by its Wise id, so a sync never duplicates anything.

Each sync brings in, for **every profile your token can see**, personal and business alike:

- **Balances**: one account per currency balance ("Wise USD", "Wise Business EUR") and one per Jar ("Wise Jar: Holiday (EUR)"), with Wise's balance.
- **Activity**: card payments, transfers sent and received, money added, and Wise's fees, each on the balance it moved, for the amount that left or reached it (fees included).
- **Conversions and Jar moves**: a debit on one balance and a credit on the other, filed under Securo's **Transfers** category so they don't count as spending or income.

The first sync reads your whole history. A long one takes a few syncs, each continuing where the last stopped. Later syncs re-read the last 30 days, so a pending payment shows up as pending and is updated once Wise completes it. A pending payment Wise cancels drops to 0 and is marked "(cancelled)".

For a send funded partly or entirely from outside Wise, the debit shows the full cost and the recipient. A separate credit under **Transfers** shows only the amount paid from outside Wise. For example, a send costing 100 BRL with 60 BRL paid by Pix reduces your Wise balance by 40 BRL.

If Wise hides the payment details, returns an empty list or fails to answer, you may see only the debit until a later sync can verify the funding. If part of the send came from outside Wise and the amounts, currency or payment methods cannot be reconciled, look for a zero debit tagged `#wise-needs-review`. Check the send in Wise before adding anything manually. The plugin retries when the send appears again in the sync window.

Checking how a send was paid takes one extra request to Wise per send, so the first sync of a long history makes many of them. Verified answers are remembered. Sends whose details are hidden, empty or unclear are asked about again on every sync for 30 days.

Card payments carry the amount and the merchant's name. Wise doesn't give a token the merchant's category, location or the original foreign amount.

When a balance is short, Wise can pay one card payment from several balances, and it doesn't tell a token how much came from each. Such a payment syncs with the merchant's name and an amount of 0, under the plugin's **Needs review** category and tagged `#wise-needs-review`; its notes say what was paid and from which balances. Find them by that category or tag, look each one up in Wise, and add each part as a transaction on its Wise balance: later syncs leave those alone.

Securo notifies you once about each payment tagged `#wise-needs-review`, after Wise completes it, and the notification opens the transaction. Payments more than 30 days old when you connect share a single notification for each profile, once its history is read. If more than 20 recent ones need a check, the newest get their own and the rest share one. If you update from 0.5.0 or earlier, you hear about payments from the last 30 days; find older ones by the category or tag. To stop these, turn off **Payment to review** in Securo's notification preferences.

## Who can use it

Wise lets you create an API token only from a **Wise business account**. That token also reads your personal profile. Without a business account:

| Your Wise account | How to get it into Securo |
|---|---|
| Business (with or without a personal profile) | This plugin |
| Personal, in the EU or UK | Securo's built-in **Enable Banking** connection, if it lists Wise for your country |
| Personal, anywhere else | Download a statement from Wise (CSV or QIF) and use Securo's **Import** |

The plugin can't read Wise's balance statements either way: outside the US, Canada, Australia, New Zealand, Singapore and Malaysia, Wise requires an extra verification an API token can't give. It reads the activity feed instead, which on a real account adds up to Wise's balances exactly.

## Set up Wise

1. Sign in to Wise and open **Settings → Integrations and tools → API tokens** ([direct link](https://wise.com/your-account/integrations-and-tools/api-tokens)).

   ![Wise's API tokens page with no tokens yet, and the Add new token button](docs/images/wise-no-tokens.png)

2. **Add new token**, give it a name, and pick **Read only**. Leave "Allowed IPs" empty unless your Securo server has a fixed public IP; if you fill it in, include that IP.

   ![Wise's Create an API token form with Read only selected](docs/images/wise-create-token.png)

3. Confirm with Wise's 2-step verification. The token shows on the API tokens page with **Limited permissions**; **Reveal key** shows it, to copy.

   ![Wise's API tokens page listing a read-only token, with Limited permissions and Reveal key](docs/images/wise-token-list.png)

## Set up Securo

Your Securo instance needs plugins with code turned on (`PLUGINS_ENABLED=true` and the `plugins` Compose profile), Securo **0.30.0 or later** (an older Securo is offered the plugin's 0.5.0). See [Securo's plugin docs](https://docs.usesecuro.com/docs/features/plugins).

1. As the workspace owner, install **Wise** from the plugin catalog.
2. On **Accounts**, click **+ Connect Bank**, pick **Wise API token** under "From your plugins", and paste the token.
3. The first sync starts on its own; **Sync now** under Bank Connections runs another.

If the token stops working (revoked, or Wise refuses it), the connection asks for it again: use **Reconnect** under Bank Connections and paste a new one. Disconnecting removes the accounts, as for any connected bank.

Dates are the day Wise recorded each activity in your workspace's timezone, as Securo has it set. A transaction keeps the date it was first synced with: changing the timezone, or updating from an earlier version of this plugin, which dated in UTC, dates only activity Securo hasn't stored yet.

## What it can reach

- `api.wise.com`, to read your profiles, balances, activity and payments funding outgoing transfers

It has no access to your Securo data: it hands the records back, and Securo writes them. Your token is stored encrypted by Securo and only passed to this plugin.

## Development

```bash
uv run --python 3.14 --group dev pytest -q
```

The plugin itself uses only the Python standard library. [DESIGN.md](DESIGN.md) explains its decisions and [docs/wise-api.md](docs/wise-api.md) what Wise's API returns. The texts are in `securo_wise/locales/`, one JSON file per language. Notifications are shown in each person's language; to add one, copy `pt-BR.json` to its code (such as `es.json` or `es-MX.json`) and translate it. Transaction descriptions, notes and errors are in English only, in `en.json`. Two scripts help look at real data without copying it into the repo:

- `scripts/sample.py` writes a redacted sample of what Wise returns for a token (digits become 9, names become X). It refuses to write inside the repo.
- `scripts/sandbox.py` creates test activity in a Wise sandbox account (`api.wise-sandbox.com`, fake money). It needs a full-access sandbox token.

## Sample

A Wise sandbox account (fake money) synced into Securo, with money received, card payments, a send, conversions and a Jar. Each balance and the Jar become an account. The categories were set in Securo: Wise doesn't give one.

On the dashboard, the Wise balances count toward the available balance and net worth, money received toward income, and card payments toward spending:

![Securo's dashboard: Wise balances in the available balance, money received in monthly income, card payments in monthly expenses and spending by category](docs/images/securo-dashboard.png)

On **Accounts**, they sit under one **Wise** bank connection:

![Securo's Accounts page with the Wise connection: a personal and a business account in AUD, EUR, GBP and USD, and a Holiday Jar](docs/images/securo-accounts.png)

Card payments land on the balance they were paid from, with the merchant's name. Conversions and Jar moves land on both balances, under **Transfers**.

![Securo's Transactions page: Wise card payments by merchant, each on its Wise balance](docs/images/securo-transactions.png)

## License

MIT
