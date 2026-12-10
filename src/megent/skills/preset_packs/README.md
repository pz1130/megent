# Preset skill packs

`docx/`, `pdf/`, `pptx/` and `xlsx/` are copied unchanged from
https://github.com/anthropics/skills (folder `skills/`, commit `e4bb5d960d87126ff3b3a8af1a104b7db67560ba`).
They are Apache License 2.0; each folder keeps its own `LICENSE.txt`.

MEgent installs them into both drawers at every start (`megent/skills/presets.py`) and tells the agent to
read the matching one before it reads, edits or creates a Word, PDF, PowerPoint or Excel file. The libraries
they expect are built once into a shared toolbox (`megent/skills/doctools.py`).

To update: copy the four folders from a newer commit over these ones, update the commit above, and bump the
pinned versions in `doctools.py` if the skills now expect different libraries.
