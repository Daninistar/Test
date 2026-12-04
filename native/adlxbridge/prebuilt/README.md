# adlxbridge.exe precompilado

Para no tener que instalar Visual Studio (~12 GB) solo por este programa.

- Compilado con MinGW-w64 (g++ 13.2, x86-64, estático: solo depende de KERNEL32 y msvcrt, que trae Windows) con `../build_mingw.sh`.
- Fuente: `../src/main.cpp` + ADLX SDK commit `32b5a740d42295c5dfe9026b9f52683da0f3af91`.
- SHA-256: `316b46a8b7b65f0cc985bbb84d32546e6449130d7afeaa590367348752b3315d`
- Las interfaces de ADLX que usa no tienen métodos virtuales sobrecargados ni destructores virtuales, así que el ABI de vtable de MinGW coincide con el de MSVC. Aun así **no se ha probado en una RX 6550M real**: si `python -m rnforge status` no muestra la GPU, compílalo con MSVC (`install_windows.ps1 -BuildBridge`).

Para verificarlo: `Get-FileHash adlxbridge.exe` debe dar el SHA-256 de arriba, o recompílalo tú con `build_mingw.sh` (desde WSL o Linux).
