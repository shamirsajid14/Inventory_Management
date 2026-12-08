document.querySelector("[data-print]")?.addEventListener("click", async () => {
    await Promise.allSettled([...document.querySelectorAll(".product-label img")].map((image) => image.decode()));
    window.print();
});
