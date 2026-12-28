// Suivi des paiements : recherche en direct et dépôt du fichier. Sans JavaScript, tout reste utilisable.
(function () {
    const filters = document.getElementById("pt-filters");
    const results = document.getElementById("pt-results");
    let timer, request;

    // Sur téléphone, les onglets défilent : celui qui est choisi doit être visible
    const tabs = filters.querySelector(".pt-tabs");
    tabs.scrollLeft = tabs.querySelector("input:checked").parentElement.offsetLeft - 15;

    function search() {
        if (request) request.abort();
        request = new AbortController();
        const params = new URLSearchParams(new FormData(filters));
        history.replaceState(null, "", "?" + params);
        params.set("partial", "1");
        results.setAttribute("aria-busy", "true");
        fetch("?" + params, {signal: request.signal})
            .then(response => {
                if (!response.ok || response.redirected) throw new Error();
                return response.text();
            })
            .then(html => {
                results.innerHTML = html;
                results.removeAttribute("aria-busy");
                // Recherche lancée depuis le bas de la liste : on remonte aux premiers résultats
                const hidden = filters.getBoundingClientRect().bottom - results.getBoundingClientRect().top;
                if (hidden > 0) window.scrollBy(0, -hidden);
            })
            .catch(error => {
                if (error.name === "AbortError") return;
                results.removeAttribute("aria-busy");
                results.innerHTML = '<p class="pt-alert pt-missing">La recherche n\'a pas abouti. Vérifiez votre connexion, puis rechargez la page.</p>';
            });
    }

    filters.addEventListener("input", function (event) {
        clearTimeout(timer);
        timer = setTimeout(search, event.target.name === "q" ? 250 : 0);
    });
    filters.addEventListener("submit", function (event) {
        event.preventDefault();
        clearTimeout(timer);
        search();
    });

    const upload = document.getElementById("pt-upload");
    if (!upload) return;
    const drop = upload.querySelector(".pt-drop");
    const file = upload.querySelector("input[type=file]");
    const sourceName = upload.querySelector("[name=source_name]");

    upload.classList.add("pt-auto");
    file.addEventListener("change", function () {
        if (!file.files.length) return;
        drop.querySelector("strong").textContent = file.files[0].name;
        drop.querySelector(".pt-drop-hint").textContent = "Lecture du fichier…";
        upload.requestSubmit();
    });
    ["dragenter", "dragover"].forEach(name => drop.addEventListener(name, function (event) {
        event.preventDefault();
        drop.classList.add("pt-over");
    }));
    ["dragleave", "drop"].forEach(name => drop.addEventListener(name, () => drop.classList.remove("pt-over")));
    drop.addEventListener("drop", function (event) {
        event.preventDefault();
        if (!event.dataTransfer.files.length) return;
        file.files = event.dataTransfer.files;
        file.dispatchEvent(new Event("change"));
    });
    if (sourceName) {
        sourceName.hidden = true;
        upload.addEventListener("change", function (event) {
            if (event.target.name !== "source") return;
            const isNew = event.target.value === "new";
            sourceName.hidden = !isNew;
            sourceName.required = isNew;
            if (isNew) sourceName.focus();
        });
    }
})();
