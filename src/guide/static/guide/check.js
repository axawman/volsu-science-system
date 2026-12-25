(() => {
    const root = document.getElementById("gost-check");
    const form = root.querySelector("form");
    const input = form.elements.files;
    const upload = document.getElementById("gost-upload");
    const list = document.getElementById("gost-files");
    const errors = document.getElementById("gost-check-errors");
    const status = document.getElementById("gost-check-status");
    const results = document.getElementById("gost-check-results");
    const {limit, maxSize, maxTotal} = form.dataset;
    const mib = 1024 * 1024;
    let files = [];
    let busy = false;

    function showError(message) {
        errors.textContent = message;
        errors.focus();
    }

    function size(bytes) {
        const unit = bytes < mib ? "КиБ" : "МиБ";
        const value = bytes < mib ? Math.ceil(bytes / 1024) : bytes / mib;
        return value.toLocaleString("ru-RU", {maximumFractionDigits: 2}) + " " + unit;
    }

    function renderFiles() {
        const empty = files.length === 0;
        document.getElementById("gost-drop").hidden = !empty;
        document.getElementById("gost-selection").hidden = empty;
        document.getElementById("gost-submit").hidden = empty;
        document.querySelector("#gost-selection [data-browse]").hidden = files.length >= Number(limit);
        const total = files.reduce((sum, file) => sum + file.size, 0);
        document.getElementById("gost-total").textContent = empty ? "" :
            `Выбрано ${files.length} из ${limit} · ${size(total)} из ${maxTotal} МиБ`;
        list.replaceChildren();
        files.forEach((file, index) => {
            const row = document.createElement("li");
            const name = document.createElement("span");
            name.textContent = file.name;
            const weight = document.createElement("span");
            weight.className = "text-soft small";
            weight.textContent = size(file.size);
            const remove = document.createElement("button");
            remove.type = "button";
            remove.setAttribute("aria-label", "Убрать " + file.name);
            remove.textContent = "×";
            remove.addEventListener("click", () => {
                files.splice(index, 1);
                errors.replaceChildren();
                status.replaceChildren();
                renderFiles();
                const next = list.children[Math.min(index, files.length - 1)];
                (next ? next.lastChild : root.querySelector("[data-browse]")).focus();
            });
            row.append(name, weight, remove);
            list.append(row);
        });
    }

    function validate(batch) {
        if (!batch.length) return "Выберите файл .docx.";
        if (batch.length > Number(limit)) return `За один раз можно выбрать до ${limit} файлов.`;
        for (const file of batch) {
            if (!/\.docx$/i.test(file.name)) return `«${file.name}» нужно сохранить в формате Word (.docx).`;
            if (!file.size) return `Файл «${file.name}» пуст.`;
            if (file.size > maxSize * mib) return `«${file.name}» превышает лимит ${maxSize} МиБ.`;
        }
        if (batch.reduce((sum, file) => sum + file.size, 0) > maxTotal * mib) {
            return `Общий размер файлов превышает ${maxTotal} МиБ. Отправьте их по отдельности.`;
        }
    }

    function addFiles(picked) {
        if (busy || !picked.length) return;
        const batch = [...files, ...picked];
        const problem = validate(batch);
        if (problem) return showError(problem);
        files = batch;
        errors.replaceChildren();
        status.replaceChildren();
        renderFiles();
        form.querySelector('button[type="submit"]').focus();
    }

    root.querySelectorAll("[data-browse]").forEach(button => {
        button.addEventListener("click", () => input.click());
    });
    input.addEventListener("change", () => {
        addFiles(input.files);
        input.value = "";
    });
    upload.addEventListener("dragover", event => {
        event.preventDefault();
        if (!busy) upload.classList.add("dragging");
    });
    upload.addEventListener("dragleave", event => {
        if (!upload.contains(event.relatedTarget)) upload.classList.remove("dragging");
    });
    upload.addEventListener("drop", event => {
        event.preventDefault();
        upload.classList.remove("dragging");
        addFiles(event.dataTransfer.files);
    });

    function download(filename, blob) {
        const link = document.createElement("a");
        link.href = URL.createObjectURL(blob);
        link.download = filename;
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    }

    function attachmentName(response) {
        const header = response.headers.get("Content-Disposition") || "";
        if (!header.startsWith("attachment")) return null;
        const encoded = header.match(/filename\*=utf-8''([^;]+)/i);
        const plain = header.match(/filename="([^"]+)"/i);
        return encoded ? decodeURIComponent(encoded[1]) : (plain ? plain[1] : "ГОСТ-исправление");
    }

    function offerCopy(blob, name, changes) {
        download(name, blob);
        if (files.length > 1) {
            status.textContent = "Архив подготовлен. Перечень изменений и ошибок — в файле «Что исправлено.txt».";
        } else {
            status.textContent = changes === "0" ? "Копия без изменений. Проверьте замечания вручную." :
                "Копия подготовлена. Исправлений: " + changes + ".";
            const recheck = document.createElement("button");
            recheck.type = "button";
            recheck.textContent = "Проверить копию";
            recheck.className = "btn btn-primary";
            // Копию отправляем на проверку только по запросу пользователя.
            recheck.addEventListener("click", () => submitFiles([new File([blob], name, {type: blob.type})], false));
            status.append(recheck);
        }
        status.focus();
    }

    async function submitFiles(batch, fix) {
        if (busy) return;
        const problem = validate(batch);
        if (problem) return showError(problem);
        const data = new FormData(form);
        data.delete("files");
        for (const file of batch) data.append("files", file);
        if (fix) data.set("action", "fix");

        busy = true;
        errors.replaceChildren();
        status.textContent = fix ? "Готовим копию…" : "Проверяем оформление…";
        root.querySelectorAll("button").forEach(button => { button.disabled = true; });
        try {
            const response = await fetch(window.location.href, {method: "POST", body: data});
            if (response.redirected) {
                window.location.reload();
                return;
            }
            if (response.status === 413) throw new Error("Сервер отклонил загрузку. Отправьте файлы по отдельности.");
            if (!response.ok) throw new Error("Проверка недоступна. Обновите страницу и повторите попытку.");

            const name = attachmentName(response);
            if (name) {
                offerCopy(await response.blob(), name, response.headers.get("X-Gost-Fixes"));
                return;
            }
            const page = new DOMParser().parseFromString(await response.text(), "text/html");
            const reports = page.getElementById(results.id);
            if (!reports?.children.length) {
                const message = page.getElementById(errors.id)?.innerText.trim();
                throw new Error(message || "Не удалось получить результаты проверки.");
            }
            files = batch;
            form.hidden = true;
            document.getElementById("gost-help").hidden = true;
            status.replaceChildren();
            results.replaceChildren(...reports.childNodes);
            results.focus();
            root.scrollIntoView({block: "nearest"});
        } catch (error) {
            status.replaceChildren();
            showError(error instanceof TypeError ? "Не удалось отправить файлы. Проверьте соединение." : error.message);
        } finally {
            busy = false;
            root.querySelectorAll("button").forEach(button => { button.disabled = false; });
        }
    }

    form.addEventListener("submit", event => {
        event.preventDefault();
        submitFiles(files, event.submitter?.value === "fix");
    });

    // Текст уже получен при проверке. Для скачивания новый запрос не нужен.
    results.addEventListener("click", event => {
        const button = event.target.closest("[data-download-report]");
        if (!button) return;
        const reports = JSON.parse(document.getElementById("gost-report-texts").textContent);
        const target = button.dataset.downloadReport;
        const report = target === "all" ? null : reports[Number(target)];
        const name = report ? "ГОСТ-проверка — " + report.filename.replace(/\.docx$/i, "") + ".txt" : "ГОСТ-проверка.txt";
        const text = report ? report.text : reports.map(item => item.text).join("\n" + "=".repeat(60) + "\n\n");
        download(name, new Blob(["\ufeff" + text], {type: "text/plain;charset=utf-8"}));
    });

    input.required = false;
    root.classList.add("interactive");
    renderFiles();
})();
