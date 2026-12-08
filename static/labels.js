(() => {
    const form = document.querySelector("#label-picker");
    const search = document.querySelector("#label-search");
    const category = document.querySelector("#label-category");
    const empty = document.querySelector("#label-empty");
    const rows = [...form.querySelectorAll("tr[data-id]")];

    function filterProducts() {
        const term = search.value.trim().toLocaleLowerCase();
        let visible = 0;
        for (const row of rows) {
            const matchesSearch = row.dataset.name.toLocaleLowerCase().includes(term) || row.dataset.id.includes(term);
            const matchesCategory = !category.value || row.dataset.category === category.value;
            row.hidden = !(matchesSearch && matchesCategory);
            if (!row.hidden) visible++;
        }
        empty.hidden = visible > 0;
    }

    for (const row of rows) {
        const selected = row.querySelector('input[type="checkbox"]');
        const copies = row.querySelector('input[type="number"]');
        const updateCopies = () => { copies.disabled = !selected.checked; };
        selected.addEventListener("change", updateCopies);
        updateCopies();
    }
    search.addEventListener("input", filterProducts);
    search.addEventListener("keydown", (event) => {
        if (event.key === "Enter") event.preventDefault();
    });
    category.addEventListener("change", filterProducts);
    filterProducts();
})();
