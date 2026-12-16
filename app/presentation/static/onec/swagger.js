// app/presentation/static/onec/swagger.js
SwaggerUIBundle({
    dom_id: "#swagger-ui",
    url: "/openapi.json",
    validatorUrl: null,
    deepLinking: true,
    persistAuthorization: false,
    defaultModelsExpandDepth: -1,
    docExpansion: "list",
    presets: [SwaggerUIBundle.presets.apis]
});
