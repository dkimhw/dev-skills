/** Sum of a list of amounts in cents. */
export const sum = (amounts) => amounts.reduce((total, amount) => total + amount, 0);
