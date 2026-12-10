document.querySelector("[data-print]")?.addEventListener("click", async () => {
    const images = document.querySelectorAll(".label-preview img, .receipt-reference img");
    await Promise.allSettled([...images].map((image) => image.decode()));
    window.print();
});
