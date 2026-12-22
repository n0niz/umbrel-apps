# Company Ledger for Umbrel

Install Company Ledger from the n0niz Apps community store as the Umbrel owner. Keep Umbrel login enabled. No Portainer or other app is needed. The first launch installs German and English OCR and PDF utilities. Only the authenticated app proxy exposes the service on port 8876.

The owner can retrieve the random app password from the app data folder at `data/ledger-password.txt`. On a standard installation the owner can read it in their private Umbrel terminal with `cat ~/umbrel/app-data/n0niz-company-ledger/data/ledger-password.txt`. Do not send it to other people or include it in support logs. Back up the data folder privately.

Right-click Company Ledger and select Share with users, then Share with everyone to display it on all current and future member dashboards. All users see the same login. The separate password gives full read and write access including receipts, wages and backup downloads. Only the authorised bookkeeper should have that password. There are no separate in-app roles.

The German interface opens with an empty catalogue. Add services in Preise or import a compatible monthly workbook through Excel, review the preview and confirm once. No spreadsheet or database is bundled. Take a backup before importing. Year and month CSV exports are for review. Keep original fiscal, payroll and tax records in their required systems. This is a reconciliation tool, not a certified cash register.

Use only one installation. This package has its own data directory and does not migrate any existing standalone database. Do not run another service on port 8876.
