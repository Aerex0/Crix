---
name: clean-downloads
description: Tidy ~/Downloads - sort files into folders by type, find duplicates and old installers, and trash what the user approves.
triggers: ["clean my downloads", "clean up downloads", "organize my downloads", "tidy downloads"]
tools: [find_files, move_file, run_command, list_reminders]
args:
  older_than_days: {description: "Only touch files older than this", default: 14}
---
Be conservative: move, never delete outright. Deletions go through the trash and need confirmation.

1. Survey: find_files in ~/Downloads (top level only) and group by type. Report counts and total size in one sentence: "You have 214 files, 6.1 GB: 80 PDFs, 40 images, 25 archives, 12 installers...".
2. Skip anything modified in the last {{older_than_days}} days and anything still downloading (.part, .crdownload).
3. Propose a plan and ask once before acting:
   - Documents (pdf, docx, odt, txt, md, csv, xlsx) → ~/Downloads/Documents
   - Images (png, jpg, jpeg, webp, gif, svg, heic) → ~/Downloads/Images
   - Archives (zip, tar.*, 7z, rar) → ~/Downloads/Archives
   - Video/Audio → ~/Downloads/Media
   - Installers (AppImage, deb, rpm, exe, msi, dmg, pkg.tar.zst) → suggest trashing ones older than 30 days
   - Exact duplicates: find with run_command("fdupes -r ~/Downloads") if installed, else compare names like "file (1).pdf"; suggest trashing the copies.
4. After the user approves, use move_file for each move (create the folders as needed). Trash only items the user approved.
5. Finish with: how many files moved, how much space freed.
