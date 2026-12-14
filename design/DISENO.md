# Diseño del PDF — dirección «Tarjetas»

Elegida el 10/12/2026 entre 10 bocetos (`docs/bocetos/`, se regeneran con `docs/bocetos/generar.py`).
Es una dirección **provisional**: se itera con el piloto según lo que necesite el pintor.

- **Tokens:** [`tokens.json`](tokens.json). Es la única fuente de colores, tipografías, espaciados y radios;
  `app/docs_gen.py` los lee al arrancar.
- **Tipografía:** Plus Jakarta Sans (licencia OFL), incrustada desde `assets/fonts/`, en tres pesos: 400 texto,
  600 conceptos e importes, 800 título y total.
- **Composición:** fondo gris azulado `page`. Tarjetas blancas con radio de 4 mm y sombra mínima: cabecera con
  logo y datos del profesional, cliente, partidas (cabecera lavanda) y totales. El total va en una píldora índigo.
- **Idiomas:** castellano y valenciano (`L` en `docs_gen.py`, `nombre_ca` y `estancias_ca` en el pack del sector).
  El pintor lo cambia diciendo «documents en valencià» / «documentos en castellano».
- **Logo:** si el pintor manda una foto, va en la esquina superior izquierda. Si no, sale un cuadrado índigo con sus
  iniciales.
- **Presupuesto:** fecha de validez (30 días) y espacio de firma «Acepto el presupuesto».
- **Factura:** sin firma, con forma de pago (IBAN), presupuesto de origen y la nota legal del IVA reducido cuando
  aplica.

Pendiente de iterar con el piloto: color de marca propio del pintor (sustituir `primary`), condiciones de pago
personalizadas, fotos de la obra y versión bilingüe.
