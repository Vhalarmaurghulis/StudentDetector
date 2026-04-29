# Python version for StudentDetector

**pyodbc** (SQL Server) does not ship prebuilt wheels for Python 3.15+. On Windows you need either:

- **Recommended:** Use **Python 3.11, 3.12, or 3.13** so `pip install pyodbc` gets a binary wheel (no Visual C++ needed).
- Or install [Microsoft C++ Build Tools](https://visualstudio.microsoft.com/visual-cpp-build-tools/) and build pyodbc from source.

## Recreate venv with Python 3.12

If you currently have a venv using Python 3.15 and see "Failed building wheel for pyodbc":

1. **Install Python 3.12** from [python.org/downloads](https://www.python.org/downloads/) (e.g. "Windows installer (64-bit)"). During setup, check **"Add python.exe to PATH"** if you want `python` in new terminals.

2. **Remove the old venv** (optional; backup if needed):
   ```powershell
   Remove-Item -Recurse -Force .venv
   ```

3. **Create a new venv** with Python 3.12:
   ```powershell
   # If Python 3.12 is on PATH:
   python3.12 -m venv .venv
   # Or use the full path, e.g.:
   # C:\Users\admin\AppData\Local\Programs\Python\Python312\python.exe -m venv .venv
   ```

4. **Activate and install**:
   ```powershell
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

After that, the default stack installs without `pyodbc`. For SQL Server contact lookup, also run:

```powershell
pip install -r requirements-sql.txt
```

On Python 3.12–3.13, `pyodbc` should install without building from source.
