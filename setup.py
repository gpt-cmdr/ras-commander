from setuptools import setup, find_packages
from setuptools.command.build_py import build_py
import subprocess
from pathlib import Path


# The native (Rust) HDF engine is ras-commander's default HDF engine. It is
# published as binary wheels only for CPython on Windows x64, Linux x64
# (manylinux_2_28) and macOS arm64, so the marker limits the dependency to those
# platforms and pip never tries to compile the Rust source distribution
# elsewhere. Where the extension is not installed, every read uses h5py.
FAST_HDF_REQUIREMENT = 'ras-commander-fast-hdf>=0.5.0,<0.6'
FAST_MAP_REQUIREMENT = 'ras-commander-fast-map>=0.26.0,<0.27'
FAST_MAP_WHEEL_MARKER = (
    '(platform_system == "Windows" and platform_machine == "AMD64")'
    ' or (platform_system == "Linux" and platform_machine == "x86_64")'
)
FAST_HDF_WHEEL_MARKER = (
    'platform_python_implementation == "CPython" and ('
    '(platform_system == "Windows" and platform_machine == "AMD64")'
    ' or (platform_system == "Linux" and platform_machine == "x86_64")'
    ' or (platform_system == "Darwin" and platform_machine == "arm64"))'
)
# The native DSS engine (FAST-DSS) is published as abi3 wheels for CPython 3.10+ on
# Windows x64, Linux x86_64/aarch64 (manylinux and musllinux) and, from 0.3.0, macOS
# arm64/x86_64. The marker keeps pip from compiling the Rust source distribution
# elsewhere (Windows ARM64, PyPy). 0.3.0 is also the first release with
# write_batch(mode="replace").
FAST_DSS_MACOS_WHEELS_PUBLISHED = True
FAST_DSS_REQUIREMENT = ('ras-commander-fast-dss>=0.3.0,<0.4' if FAST_DSS_MACOS_WHEELS_PUBLISHED
                        else 'ras-commander-fast-dss>=0.1.3,<0.3')
# taudem-fast (Rust TauDEM) is RasTauDem's default engine. Its wheels carry the
# executable for Windows x64 and Linux x86_64 only (no sdist), so the marker
# matches FAST_MAP_WHEEL_MARKER. Elsewhere RasTauDem uses C++ TauDEM.
TAUDEM_FAST_REQUIREMENT = 'taudem-fast>=0.1.1,<0.2'
FAST_DSS_WHEEL_MARKER = (
    'platform_python_implementation == "CPython" and ('
    '(platform_system == "Windows" and platform_machine == "AMD64")'
    ' or (platform_system == "Linux" and platform_machine == "x86_64")'
    ' or (platform_system == "Linux" and platform_machine == "aarch64")'
    + (' or (platform_system == "Darwin" and platform_machine == "arm64")'
       ' or (platform_system == "Darwin" and platform_machine == "x86_64")'
       if FAST_DSS_MACOS_WHEELS_PUBLISHED else '')
    + ')'
)
FAST_DSS_DEPENDENCY = f'{FAST_DSS_REQUIREMENT}; {FAST_DSS_WHEEL_MARKER}'
# The opt-in mesh engine (fast-mesh) is an optional external executable
# that RAS Commander drives as a subprocess; HEC-RAS stays the default mesh
# engine. Release 0.1.1 is published on PyPI as wheels for Windows x64 and
# Linux x86_64 (manylinux_2_28), so the marker keeps pip from requesting a
# source build on unsupported platforms. With FAST_MESH_PUBLISHED = True, the
# broad ``full``/``all`` extras also include the wheel on supported platforms.
FAST_MESH_REQUIREMENT = 'ras-commander-fast-mesh>=0.1.1,<0.2'
FAST_MESH_WHEEL_MARKER = (
    '(platform_system == "Windows" and platform_machine == "AMD64")'
    ' or (platform_system == "Linux" and platform_machine == "x86_64")'
)
FAST_MESH_DEPENDENCY = f'{FAST_MESH_REQUIREMENT}; {FAST_MESH_WHEEL_MARKER}'
FAST_MESH_PUBLISHED = True
FAST_MESH_IN_BROAD_EXTRAS = [FAST_MESH_DEPENDENCY] if FAST_MESH_PUBLISHED else []

# Keep the default installation import-safe and suitable for inventory/HDF work.
# Feature groups are additive so batch runners can install only what they use.
CORE_DEPENDENCIES = [
    'h5py',
    'numpy',
    'pandas',
    f'{FAST_HDF_REQUIREMENT}; {FAST_HDF_WHEEL_MARKER}',
    f'{TAUDEM_FAST_REQUIREMENT}; {FAST_MAP_WHEEL_MARKER}',
    # RasDss.backend "auto" (the default) uses FAST-DSS when it is installed and ready,
    # otherwise the Java backend.
    FAST_DSS_DEPENDENCY,
]

COMPUTE_DEPENDENCIES = [
    'psutil>=5.7.0',  # Process supervision and the default dialog watchdog
    'pywin32>=227; sys_platform == "win32"',  # Windows dialog watchdog primitives
]

FULL_FEATURE_DEPENDENCIES = [
    f'{FAST_MAP_REQUIREMENT}; {FAST_MAP_WHEEL_MARKER}',
    'requests',
    'tqdm',
    'scipy',
    'xarray',
    'geopandas',
    'matplotlib',
    'shapely>=2.0',
    'rasterio',
    'affine>=3',  # ras_commander.fim composes transforms with Affine @ Affine
    'rioxarray',
    'cfgrib>=0.9.10',
    'eccodes>=2.28',
    'pyarrow>=14.0',
    'pyproj',
    'rasterstats',
    'rtree',
    'fsspec>=2023.0.0',
    'hms-commander>=0.3.1',
]


class CustomBuildPy(build_py):
    def run(self):
        # Clean up __pycache__ folders
        root_dir = Path(__file__).parent
        for pycache_dir in root_dir.rglob('__pycache__'):
            if pycache_dir.is_dir():
                for cache_file in pycache_dir.iterdir():
                    cache_file.unlink()  # Delete each file
                pycache_dir.rmdir()      # Delete the empty directory
                print(f"Cleaned up: {pycache_dir}")

        # Skip knowledge base generation on ReadTheDocs (causes build timeout)
        # and in CI environments where it's not needed
        import os
        if os.environ.get('READTHEDOCS') or os.environ.get('CI'):
            print("Skipping knowledge base generation (docs/CI build detected)")
        else:
            # Run the summary_knowledge_bases.py script
            script_path = Path(__file__).parent / 'ai_tools' / 'generate_llm_knowledge_bases.py'
            try:
                subprocess.run(['python', str(script_path)], check=True)
            except subprocess.CalledProcessError:
                print("Warning: Knowledge base generation script failed, continuing with build")
            except FileNotFoundError:
                print("Warning: Knowledge base generation script not found, continuing with build")

        # Continue with the regular build process
        super().run()

setup(
    name="ras-commander",
    version="0.130.0",
    packages=find_packages(include=['ras_commander', 'ras_commander.*']),
    include_package_data=True,
    package_data={
        "ras_commander": [
            "LLM_GUIDE.md",
            "fim/THIRD_PARTY_NOTICES.md",
            "resources/*.json",
            "resources/templates/*/*",
        ],
        "ras_commander.hdf": [
            "_hdf_leave_out_table.json",
        ],
        "ras_commander.native": [
            "InvokeRas5GeometryLandCover.ps1",
            "InvokeRas5LandCover.ps1",
            "RasStoreMapHelper.exe",
            "RasStoreMapHelper.exe.config",
            "RasStoreMapHelper.cs",
            "RasMetImportHelper.cs",
            "RasMapperTerrainExportHelper.exe",
            "RasMapperTerrainExportHelper.cs",
            "BuildRasMapperTerrainExportHelper.ps1",
        ],
    },
    python_requires='>=3.10',
    author="William M. Katzenmeyer, P.E., C.F.M.",
    author_email="info@clbengineering.com",
    description="A Python library for automating HEC-RAS 5.x-7.x operations",
    long_description=open('README.md').read(),
    long_description_content_type="text/markdown",
    url="https://github.com/gpt-cmdr/ras-commander",
    license="MIT",
    # Ship the MIT license and third-party notices in the wheel's .dist-info/licenses.
    license_files=[
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "ras_commander/fim/THIRD_PARTY_NOTICES.md",
    ],
    classifiers=[
        "Development Status :: 4 - Beta",
        "Intended Audience :: Science/Research",
        "Intended Audience :: Developers",
        "Operating System :: Microsoft :: Windows",
        "Operating System :: POSIX :: Linux",
        "Operating System :: MacOS",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3 :: Only",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Topic :: Scientific/Engineering",
        "Topic :: Scientific/Engineering :: Hydrology",
        "Topic :: Scientific/Engineering :: GIS",
    ],
    project_urls={
        "Documentation": "https://rascommander.info/ras/",
        "AI Agent Guide": "https://rascommander.info/ras/llms.txt",
        "Citation": "https://rascommander.info/ras/cite/",
        "Changelog": "https://rascommander.info/ras/development/release-notes/",
        "Issue Tracker": "https://github.com/gpt-cmdr/ras-commander/issues",
        "Source": "https://github.com/gpt-cmdr/ras-commander",
    },
    cmdclass={
        'build_py': CustomBuildPy,
    },
    install_requires=CORE_DEPENDENCIES,
    extras_require={
        # No longer needed: the native HDF engine is a core dependency on the
        # platforms that have wheels. Kept so existing install commands work.
        # Without the platform marker, these extras also request the engine on
        # other platforms, where pip builds it from source (needs Rust).
        # "fast-hdf" is an alias.
        'fast': [FAST_HDF_REQUIREMENT],
        'fast-hdf': [FAST_HDF_REQUIREMENT],
        # Lean Windows/Wine batch execution through RasCmdr.compute_plan().
        # This intentionally excludes the RasControl COM interface and the
        # geospatial/plotting stack. "execution" is a descriptive alias.
        'compute': COMPUTE_DEPENDENCIES,
        'execution': COMPUTE_DEPENDENCIES,
        # Preserve the historical default feature dependency surface for
        # users who need every ras-commander module.
        'full': FULL_FEATURE_DEPENDENCIES + COMPUTE_DEPENDENCIES + FAST_MESH_IN_BROAD_EXTRAS,
        # Remote execution backends (PsExec worker has no extra deps)
        'remote': [],  # Base remote - PsExec only, no additional deps
        'remote-docker': ['docker>=6.0'],
        # paramiko backs DockerWorker SSH/SFTP staging for ssh:// Docker hosts.
        'remote-all': [
            'paramiko>=3.0',
            'docker>=6.0',
        ],
        # GUI automation and screenshot capture (Windows only)
        'gui': [
            'Pillow>=9.0',
            'psutil>=5.7.0',
            'comtypes>=1.4.0; sys_platform == "win32"',
        ],
        # Optional mapping engine and Python preparation/delivery stack.
        # Runtime calls never download or compile the engine.
        'fast-map': [f'{FAST_MAP_REQUIREMENT}; {FAST_MAP_WHEEL_MARKER}'],
        # Experimental Rust mesh engine (PyPI wheels on Windows x64 and Linux
        # x86_64; see FAST_MESH_PUBLISHED). HEC-RAS remains the default mesh
        # engine.
        'fast-mesh': [FAST_MESH_DEPENDENCY],
        'fim': ['scipy', 'geopandas', 'shapely>=2.0', 'rasterio', 'affine>=3', 'pyproj',
                f'{FAST_MAP_REQUIREMENT}; {FAST_MAP_WHEEL_MARKER}'],
        # USGS gauge data integration
        'usgs': ['dataretrieval>=1.4'],
        # FEMA eBFE archives that use Deflate64 compression (ZIP method 9).
        # Upstream publishes wheels only through CPython 3.10; keep this out of
        # the broad ``all`` extra so current Python installs do not require an
        # unqualified native source build.
        'ebfe': ['zipfile-deflate64; python_version < "3.11"'],
        # Precipitation enhancements
        'precip': [
            'xarray',
            'h5netcdf',
            'scipy',
            'rasterio',
            'rioxarray',
            'cfgrib>=0.9.10',
            'eccodes>=2.28',
            'pyproj',
            'zarr>=2.14.0',
            's3fs>=2023.0.0',
            'netCDF4>=1.6.0',
        ],
        'precip-huc12': ['pygeohydro>=0.19.0'],  # HUC12 watershed boundaries for Atlas14Variance
        # GeoParquet support without the rest of the full feature stack.
        'geoparquet': ['pyarrow>=14.0'],
        # Notebook dependencies (raster visualization, coordinate systems, precipitation examples)
        'notebooks': [
            'rasterio',
            'rioxarray',
            'cfgrib>=0.9.10',
            'eccodes>=2.28',
            'pyproj',
            'aiohttp',
            'dataretrieval>=1.4',
            'zarr>=2.14.0',
            's3fs>=2023.0.0',
            'netCDF4>=1.6.0',
            'pygeohydro>=0.19.0',
        ],
        # RasMapperLib pythonnet interop: headless mesh generation and
        # polyline profile queries for velocity, WSE, flow, time-series,
        # pipe-network, and plan-difference renderers (Windows HEC-RAS install required)
        'mesh': ['pythonnet>=3.0.5'],
        # DSS file operations. FAST-DSS (a core dependency) serves the default
        # "auto"/"native" backend. This extra adds pyjnius for the "java" and
        # "shadow" backends, which also need a Java JRE/JDK 8+.
        'dss': ['pyjnius', FAST_DSS_DEPENDENCY],
        # pydsstools writes NumPy grids directly to DSS7 for
        # write_precip_grid_arrays on the "java" backend; FAST-DSS serves the
        # "native" backend with affine and pyproj. pydsstools 3.1.0 needs NumPy<2
        # on CPython 3.10-3.12, so it stays in this opt-in extra.
        'dss-native': ['pydsstools>=3.1.0,<4', 'pyproj', 'affine',
                       FAST_DSS_DEPENDENCY],
        # Everything (all optional dependencies)
        'all': FULL_FEATURE_DEPENDENCIES + COMPUTE_DEPENDENCIES + [
            'paramiko>=3.0',
            'docker>=6.0',
            'Pillow>=9.0',
            'comtypes>=1.4.0; sys_platform == "win32"',
            'dataretrieval>=1.4',
            'zarr>=2.14.0',
            's3fs>=2023.0.0',
            'netCDF4>=1.6.0',
            'pygeohydro>=0.19.0',
            'rasterio',
            'rioxarray',
            'cfgrib>=0.9.10',
            'eccodes>=2.28',
            'pyproj',
            'aiohttp',
            'pythonnet>=3.0.5',
            'pyjnius',
            FAST_DSS_DEPENDENCY,
        ] + FAST_MESH_IN_BROAD_EXTRAS,
    })

"""
ras-commander setup.py

This file is used to build and publish the ras-commander package to PyPI.

To build and publish this package, follow these steps:

1. Ensure you have the latest versions of setuptools, wheel, and twine installed:
   pip install --upgrade setuptools wheel twine

2. Update the version number in ras_commander/__init__.py (if not using automatic versioning)

3. Create source distribution and wheel:
   python setup.py sdist bdist_wheel

4. Check the distribution:
   twine check dist/*

5. Upload to Test PyPI (optional):
   twine upload --repository testpypi dist/*

6. Install from Test PyPI to verify (optional):
   pip install --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple ras-commander

7. Upload to PyPI:
   twine upload dist/* --username __token__ --password <your_api_key>


8. Install from PyPI to verify:
   pip install ras-commander

Note: Ensure you have the necessary credentials and access rights to upload to PyPI.
For more information, visit: https://packaging.python.org/tutorials/packaging-projects/

"""
