# Guía de pruebas aisladas: ScrimsLoL

Esta guía es un plan de integración, no una certificación de que Red, Discord o
Dashboard ya se hayan probado. Ejecuta las pruebas únicamente en una instancia
y un servidor de Discord creados para ello. No conectes el bot de pruebas al
servidor de producción ni ejecutes dos procesos sobre los mismos datos.

## Preparación

- Una aplicación de Discord y un bot **distintos de producción**, una instancia
  de Red con su propio directorio persistente y una copia de trabajo del cog.
  El bot de prueba necesita su propia credencial; no la incluyas en capturas,
  comandos compartidos, archivos del repositorio ni informes.
- Un servidor de pruebas, preferiblemente otro servidor independiente para
  comprobar aislamiento, y canales separados para publicaciones, colas y
  resultados. Reserva un canal privado para administrar el bot.
- Para el 5v5 completo, diez participantes humanos con cuentas de Discord distintas;
  las comprobaciones iniciales pueden realizarse con menos personas. Prepara además
  al menos un suplente, dos representantes, un administrador, un moderador y un
  usuario sin permisos. Una misma persona puede asumir varios roles cuando no
  tenga que participar simultáneamente con dos cuentas. No automatices cuentas
  personales de Discord para sustituir participantes.
- Permisos del bot en los canales de prueba para ver canales, enviar mensajes,
  incrustar enlaces, adjuntar archivos, leer historial, crear hilos privados,
  enviar mensajes en hilos y gestionar hilos. Comprueba también que pueda añadir
  y retirar participantes. La disponibilidad de hilos privados y los permisos
  efectivos deben verificarse en el servidor real de pruebas.
- Datos sintéticos: nombres de equipo y Riot ID ficticios, resultados y capturas
  sin datos personales. Anota los ID de cola, reserva, encuentro y partida que
  muestre el bot. Prepara una instalación de Dashboard compatible únicamente si
  se va a probar esa integración.

Sin credenciales de ArenCup ni NaN pueden probarse las funciones manuales. Las
pruebas locales de `unittest` tampoco requieren Red ni Discord. Los flujos de
Discord, sus permisos, Dashboard, reinicios y restauración en Red **sí** necesitan
una instancia real aislada; Discord es un servicio externo aunque ArenCup y NaN
estén desactivados.

## 1. Carga, descarga y permisos

1. Identifica el directorio de datos de la **instancia de pruebas**, comprueba
   que sea local y persistente, y confirma que solo hay un proceso Red activo.
   No reutilices datos, token ni configuración de producción.
2. Pon una copia de la versión local auditada de `scrims_lol` en un directorio
   de cogs accesible por esa instancia. Como propietario del bot de pruebas,
   añade el directorio **padre** con `[p]addpath <directorio-de-cogs>`; usa
   comillas si la ruta tiene espacios. `[p]` representa el prefijo configurado.
   Carga con `[p]load scrims_lol`. Usa esta copia local: instalar desde el
   repositorio remoto podría probar otra versión.
3. Habilita los comandos slash con `[p]slash enablecog ScrimsLoL` y
   `[p]slash sync`. Comprueba `/scrims`, `/inhouse`, `/arencup` y `/nan`, así
   como la ayuda y los comandos de prefijo disponibles. El registro y la
   propagación de slash pueden tardar; anota errores y tiempo observado.
4. Comprueba como jugador, moderador y administrador los permisos indicados por
   cada comando. Por ejemplo, un jugador no debe configurar colas ni resolver
   resultados como staff; un moderador no debe obtener automáticamente la
   configuración completa del servidor. Prueba `/scrims identity panel` con
   un Riot ID ficticio, un alias y una cuenta alternativa.
5. Descarga con `[p]unload scrims_lol`, verifica que deje de responder y carga
   de nuevo con `[p]load scrims_lol`. Los datos deben permanecer. Registra
   errores de carga o descarga sin copiar credenciales en el informe.

## 2. Scrims independientes

1. Con el representante A, crea una publicación mediante `/scrims create`.
   Comprueba que no se solicite BO2, BO3 ni BO5. El representante B acepta
   desde la publicación; anota el ID de encuentro y verifica que se cree un
   hilo privado con sus controles.
2. Ambos representantes revisan y editan las alineaciones, confirman sus lados
   y comienzan la partida. Verifica que editar una alineación retire su
   confirmación y que los controles de otra persona no otorguen permisos.
3. Un participante declara el ganador con los botones del hilo; alguien del
   equipo contrario lo confirma. Comprueba que el mismo equipo no pueda
   confirmarse y que una disputa requiera resolución del staff. Añade una
   captura sintética con `/scrims training photo` y comprueba el historial con
   `/scrims training history`.
4. Propón otra partida desde el mismo hilo y haz que el otro representante la
   acepte. Cambia al menos un jugador, una posición y los lados antes de volver
   a confirmar. Comprueba que la segunda partida tenga ID, alineación y resultado
   propios, y que la primera conserve su historial. Repite con una propuesta
   rechazada: no debe haber penalización. Finaliza voluntariamente el encuentro.
5. Comprueba que las scrims no modifiquen la clasificación de Inhouses. Usa
   `/scrims training pending`, `/scrims training panel` o
   `/scrims training thread` para probar la recuperación indicada por el bot.

## 3. Inhouses y MMR

1. Como administrador, abre `/inhouse setup` en el canal de colas. Crea una
   cola de **prueba** para comprobar el asistente y, por separado, una cola
   competitiva en el servidor aislado. Las partidas de la cola de prueba no
   modifican las estadísticas competitivas; para verificar MMR es imprescindible
   usar la cola competitiva aislada.
2. Diez participantes eligen sus posiciones con el panel. Comprueba secundaria,
   Fill y la invitación y aceptación de un dúo. Al formarse la reserva, confirma
   que aparecen diez jugadores, los dos equipos y el ready check.
3. Haz que un jugador rechace o no responda. Comprueba que quienes confirmaron
   recuperen su prioridad, que el rechazante no vuelva automáticamente y que un
   dúo afectado pueda esperar o disolverse explícitamente. Repite y acepta con
   los diez participantes; comprueba el lobby privado y sus alineaciones.
4. En el lobby, declara el ganador y confirma desde el equipo contrario. Antes
   de confirmar no debe aplicarse MMR; después comprueba los movimientos, el
   perfil con `/inhouse profile` y la clasificación con `/inhouse ranking`.
   Con configuración inicial, diez jugadores nuevos a 1000 y sin partidas
   anteriores, el caso simétrico de referencia es 1032 para ganadores y 968 para
   perdedores. Verifica los parámetros efectivos antes de comparar.
5. Publica el panel con `/inhouse ranking_post`, cambia de página si hay datos,
   corrige o anula una partida como staff con motivo y comprueba que se
   recalculen los perfiles sin perder partidas ni alineaciones posteriores.
   Repite una partida en modo de prueba y verifica que no cambie el ranking.

## 4. Reinicio y recuperación

1. Detén y arranca la instancia aislada con una cola parcialmente llena. Revisa
   sus inscripciones y botones. Repite con un ready check y con un lobby activo:
   comprueba las confirmaciones conservadas y si el plazo caducó durante la
   parada, sin asumir que Discord conservó cada control visual.
2. Elimina **solo en el servidor de pruebas** el mensaje de cola y recupéralo
   con `/inhouse restore`; usa `/inhouse active` y `/inhouse lobby` para localizar
   y recuperar una reserva o lobby. En scrims, prueba la recuperación del panel
   y del hilo desde los comandos de `training`.
3. Guarda un control anterior, modifica la alineación o prepara la partida
   siguiente e intenta usarlo: debe rechazarse si quedó obsoleto. Revisa también
   mensajes o hilos huérfanos tras un fallo simulado; SQLite y Discord no forman
   una única transacción y puede ser necesaria una limpieza manual.

## 5. Dashboard, privacidad y restauración

1. En el Dashboard aislado, comprueba los valores actuales de configuración,
   navegación, formularios, clasificación, identidad y resolución de una
   disputa. Repite con administrador, moderador y usuario sin permisos; prueba
   que otro servidor no pueda leer ni modificar esos datos. Verifica mensajes de
   error ante formularios inválidos o fallos de sincronización con Discord.
2. Comprueba el acceso al hilo privado como participante, suplente incorporado,
   jugador retirado, usuario ajeno y staff. Verifica el resultado efectivo desde
   cada cuenta: un fallo al retirar acceso **no** demuestra que se haya revocado.
3. Detén por completo el bot de pruebas y copia **todo su directorio de datos**,
   incluyendo Red Config y el directorio del cog con `identities.sqlite3` y los
   archivos auxiliares de SQLite que existan. Conserva la copia original. No
   combines una copia de Config con otra de SQLite tomada en otro momento.
4. Con el bot detenido, verifica la copia de SQLite en modo de solo lectura. Por
   ejemplo, abre Python, sustituye la ruta por la de la copia aislada y ejecuta:

   ```python
   from pathlib import Path
   import sqlite3
   db = Path(r"RUTA_A_LA_COPIA_AISLADA\identities.sqlite3").resolve()
   with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as con:
       print(con.execute("PRAGMA integrity_check").fetchall())
   ```

   Debe devolver `ok`. Si no, conserva la evidencia y no uses la copia como
   restauración verificada.
5. Con el bot todavía detenido, conserva aparte el directorio de prueba actual y
   restaura **conjuntamente** Config y SQLite desde la misma copia. Arranca una
   sola instancia de prueba y compara equipos, identidad, encuentro, partida,
   cola, clasificación y controles con las anotaciones anteriores. Nunca
   restaures esta copia sobre producción. La copia contiene datos y posiblemente
   credenciales de la instancia de prueba: protégela y elimínala según tu política.

## 6. ArenCup y NaN: preparación sin activación

- Déjalos desactivados en el servidor y las colas. No configures credenciales,
  no autorices organizaciones, no actives la política de consumo y no ejecutes
  comandos de recuperación que puedan contactar servicios. Comprueba que los
  flujos manuales de scrims e Inhouses siguen funcionando.
- Para una prueba posterior de ArenCup se necesitarán una credencial global del
  propietario, una organización y una configuración de draft autorizadas, y
  canales y destinatarios de prueba. `/arencup authorize` verifica el alcance
  contra el servicio: no lo ejecutes durante esta preparación sin llamadas.
- Para una prueba posterior de NaN se necesitarán capturas sintéticas, la
  credencial global y una política expresamente autorizada por el propietario.
  El límite diario configurado cuenta solicitudes; **no garantiza un máximo de
  créditos**. `/nan usage` consulta el servicio, por lo que tampoco forma parte
  de la preparación sin llamadas. El modo de prueba no debe enviar capturas.
- Cuando se decida probar una integración real, planifica su alcance, coste y
  permisos por separado. Nunca pegues credenciales ni enlaces privados de draft
  en el informe, capturas, logs o archivos compartidos.

## Registro de resultados

Para cada prueba anota fecha, versión local, rol empleado, ID sintético del
recurso, pasos, resultado esperado y observado, y si hubo recuperación o error.
Separa **aprobado**, **fallido** y **no probado**. No incluyas tokens, enlaces
privados, capturas con datos personales ni archivos de configuración completos.

La referencia oficial para cargar cogs locales y administrar comandos es la
[documentación de Red](https://docs.discord.red/en/stable/cog_guides/cog_manager_ui.html).
